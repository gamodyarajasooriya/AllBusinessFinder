"""Batch pipeline with SQLite/ToS-aware caching, deduplication, fill-missing-only, and cost guardrails."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import json
from pathlib import Path
import threading
from typing import Any, Callable
from urllib.parse import urlparse

import httpx

from .excel_io import ActivityRow, EnrichedActivity
from .extractors import normalize_company_name
from .guardrails import BudgetController
from .profiles import BusinessProfile
from .providers import DEFAULT_HEADERS, SearchConfig, classify_url_type, run_single_lookup, url_type_label
from .storage import Storage, build_cache_key, normalize_cache_query


class LookupCache:
    """Legacy JSON disk cache (kept for backward compatibility)."""

    def __init__(self, cache_path: Path | str = Path("cache/lookup_cache.json")) -> None:
        self.path = Path(cache_path)
        self._lock = threading.Lock()
        self._data: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if self.path.exists():
            try:
                self._data = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                self._data = {}

    def get(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            return self._data.get(key)

    def set(self, key: str, value: dict[str, Any]) -> None:
        with self._lock:
            self._data[key] = value
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self._data, indent=2, ensure_ascii=False), encoding="utf-8")


def _provider_mode_key(config: SearchConfig, strategy: str | None = None) -> str:
    if strategy == "free_only":
        return "free_web"
    if strategy == "google_places_first" and config.google_places_api_key:
        return "google_places"
    if strategy == "serper_first" and config.serper_api_key:
        return "serper"
    if strategy == "cost_optimized":
        return "cost_optimized"
    if config.google_places_api_key:
        return "google_places"
    if config.serper_api_key:
        return "serper"
    return "free_web"


def _merge_row_with_payload(
    row: ActivityRow,
    payload: dict[str, Any],
    query: str,
    profile: BusinessProfile | None,
    fill_missing_only: bool,
) -> EnrichedActivity:
    """Build EnrichedActivity preserving any pre-existing row fields when fill_missing_only is True."""
    found_email = str(payload.get("email") or "").strip()
    found_phone = str(payload.get("phone") or "").strip()
    found_website = str(payload.get("website") or "").strip()

    email = (row.existing_email or found_email) if fill_missing_only else (found_email or row.existing_email)
    phone = (row.existing_phone or found_phone) if fill_missing_only else (found_phone or row.existing_phone)
    website = (row.existing_website or found_website) if fill_missing_only else (found_website or row.existing_website)

    merged_custom: dict[str, str] = {}
    if row.existing_custom_fields:
        merged_custom.update(row.existing_custom_fields)
    for k, v in (payload.get("custom_fields") or {}).items():
        if not v:
            continue
        if fill_missing_only and merged_custom.get(k):
            continue
        merged_custom[k] = str(v)

    status_override = ""
    needs_call_override: bool | None = None
    if profile is not None:
        status_override, needs_call_override = profile.evaluate_status(
            has_phone=bool(phone),
            has_email=bool(email),
            has_website=bool(website),
            has_price=bool(payload.get("public_price")),
        )

    return EnrichedActivity(
        source=row,
        matched_name=payload.get("matched_name", "") or (row.activity if payload.get("provider") == "Existing Data (Skipped)" else ""),
        email=email,
        phone=phone,
        address=payload.get("address", ""),
        website=website,
        source_url=payload.get("source_url", "") or website,
        maps_url=payload.get("maps_url", ""),
        public_price=payload.get("public_price", ""),
        currency=payload.get("currency", ""),
        price_notes=payload.get("price_notes", ""),
        price_source=payload.get("price_source", ""),
        search_query_used=query,
        provider=payload.get("provider", ""),
        source_provider=payload.get("source_provider", ""),
        source_type=payload.get("source_type", ""),
        place_id=payload.get("place_id", ""),
        confidence=payload.get("confidence", "Low"),
        alternatives=list(payload.get("alternatives") or []),
        custom_fields=merged_custom,
        status_label_override=status_override,
        needs_call_override=needs_call_override,
    )


def _row_is_already_complete(row: ActivityRow, profile: BusinessProfile | None) -> bool:
    if profile is None:
        return False
    _, needs_action = profile.evaluate_status(
        has_phone=bool(row.existing_phone),
        has_email=bool(row.existing_email),
        has_website=bool(row.existing_website),
        has_price=False,
    )
    return not needs_action


def analyze_rows_for_estimate(
    rows: list[ActivityRow],
    *,
    profile: BusinessProfile,
    config: SearchConfig,
    strategy: str,
    storage: Storage | None = None,
    use_cache: bool = True,
    fill_missing_only: bool = True,
    dedupe_rows: bool = True,
    tenant_id: str = "default",
    share_public_cache: bool = True,
) -> dict[str, int]:
    """Inspect rows before running to count cache hits, skips, duplicates, and direct-scrape URLs."""
    mode = _provider_mode_key(config, strategy=strategy)
    fields_hash = profile.requested_fields_signature()
    tenant_scope = "shared" if share_public_cache else tenant_id

    seen_norm: set[str] = set()
    cached_rows = 0
    skipped_complete = 0
    duplicate_rows = 0
    direct_scrape_rows = 0

    for row in rows:
        if fill_missing_only and _row_is_already_complete(row, profile):
            skipped_complete += 1
            continue
        norm_name = normalize_company_name(row.activity) if dedupe_rows else ""
        if norm_name and norm_name in seen_norm:
            duplicate_rows += 1
            continue
        if norm_name:
            seen_norm.add(norm_name)

        query = row.build_search_query(profile.country_name, profile.input.query_template)
        if use_cache and storage is not None:
            ck = build_cache_key(
                normalized_query=normalize_cache_query(query, row.area, profile.country_code),
                strategy=strategy,
                provider=mode,
                requested_fields_hash=fields_hash,
                profile_version=profile.profile_version,
                tenant_scope=tenant_scope,
            )
            if storage.get_cache(ck) is not None:
                cached_rows += 1
                continue

        if row.existing_website and profile.skip_known_website_search:
            direct_scrape_rows += 1

    return {
        "cached_rows": cached_rows,
        "skipped_complete_rows": skipped_complete,
        "duplicate_rows": duplicate_rows,
        "direct_scrape_rows": direct_scrape_rows,
    }


def enrich_activities(
    rows: list[ActivityRow],
    config: SearchConfig,
    cache_path: Path | str = Path("cache/lookup_cache.json"),
    use_cache: bool = True,
    max_workers: int | None = None,
    progress_callback: Callable[[int, int, EnrichedActivity], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    *,
    profile: BusinessProfile | None = None,
    storage: Storage | None = None,
    strategy: str | None = None,
    use_gemini: str | None = None,
    allow_fallback_on_limit: bool | None = None,
    tenant_id: str = "default",
    job_id: str | None = None,
    budget_controller: BudgetController | None = None,
    fill_missing_only: bool | None = None,
    dedupe_rows: bool = True,
    share_public_cache: bool = True,
) -> list[EnrichedActivity]:
    """Enrich ActivityRow records with caching, deduplication, fill-missing-only, and cost guardrails."""
    active_strategy = strategy or (profile.default_strategy if profile is not None else None)
    mode = _provider_mode_key(config, strategy=active_strategy)
    do_fill_missing = (
        fill_missing_only
        if fill_missing_only is not None
        else (profile.fill_missing_only if profile is not None else False)
    )
    fields_hash = profile.requested_fields_signature() if profile is not None else "legacy"
    prof_id = profile.profile_id if profile is not None else "bsl_tours"
    prof_ver = profile.profile_version if profile is not None else "legacy"
    country_code = profile.country_code if profile is not None else "lk"
    country_name = profile.country_name if profile is not None else "Sri Lanka"
    query_tpl = profile.input.query_template if profile is not None else ""
    ttl_days = profile.cache_ttl_days.contacts if profile is not None else 14
    g_temp_hours = profile.cache_ttl_days.google_places_temp_hours if profile is not None else 24
    tenant_scope = "shared" if share_public_cache else tenant_id

    legacy_cache = LookupCache(cache_path) if (use_cache and storage is None) else None
    workers = max_workers or (4 if mode != "free_web" else 2)

    ordered_results: list[EnrichedActivity | None] = [None] * len(rows)
    completed_count = 0
    total = len(rows)

    # 1. Pre-split already-complete rows and duplicate entity groups (saves API credits!)
    unique_work: list[tuple[int, ActivityRow, list[int]]] = []
    norm_to_group: dict[str, int] = {}

    def _emit_immediate(idx: int, item: EnrichedActivity) -> None:
        nonlocal completed_count
        ordered_results[idx] = item
        completed_count += 1
        if progress_callback:
            progress_callback(completed_count, total, item)

    for idx, row in enumerate(rows):
        if do_fill_missing and _row_is_already_complete(row, profile):
            query = row.build_search_query(country_name, query_tpl)
            existing_src_type = url_type_label(classify_url_type(row.existing_website, profile=profile)) if row.existing_website else ""
            skip_payload = {
                "matched_name": row.activity,
                "provider": "Existing Data (Skipped)",
                "source_provider": "existing",
                "source_type": existing_src_type,
                "confidence": "High",
                "alternatives": [],
                "custom_fields": {},
            }
            _emit_immediate(idx, _merge_row_with_payload(row, skip_payload, query, profile, do_fill_missing))
            continue

        norm_key = normalize_company_name(row.activity) if (dedupe_rows and profile is not None) else ""
        if norm_key and norm_key in norm_to_group:
            group_pos = norm_to_group[norm_key]
            unique_work[group_pos][2].append(idx)
        else:
            if norm_key:
                norm_to_group[norm_key] = len(unique_work)
            unique_work.append((idx, row, []))

    def _domain_get(domain: str) -> dict[str, Any] | None:
        if not use_cache or storage is None:
            return None
        return storage.get_domain_cache(domain, requested_fields_hash=fields_hash)

    def _domain_set(domain: str, payload: dict[str, Any]) -> None:
        if not use_cache or storage is None:
            return
        storage.set_domain_cache(
            domain,
            payload,
            requested_fields_hash=fields_hash,
            ttl_days=ttl_days,
        )

    def _process(primary_idx: int, row: ActivityRow, dup_indices: list[int]) -> tuple[int, list[int], dict[str, Any], str]:
        query = row.build_search_query(country_name, query_tpl) if profile is not None else row.search_query
        norm_q = normalize_cache_query(query, row.area, country_code)

        if storage is not None and use_cache:
            ck = build_cache_key(
                normalized_query=norm_q,
                strategy=active_strategy or mode,
                provider=mode,
                requested_fields_hash=fields_hash,
                profile_version=prof_ver,
                tenant_scope=tenant_scope,
            )
            cached = storage.get_cache(ck)
            if cached is not None:
                if budget_controller is not None:
                    budget_controller.record_call("cache", "lookup", status_code=200, cache_hit=True, note=query[:80])
                return primary_idx, dup_indices, cached, query
        elif legacy_cache is not None:
            legacy_key = f"{mode}::{query.lower()}"
            cached = legacy_cache.get(legacy_key)
            if cached is not None:
                return primary_idx, dup_indices, cached, query

        with httpx.Client(headers=DEFAULT_HEADERS) as client:
            payload = run_single_lookup(
                query=query,
                activity_name=row.activity,
                area=row.area,
                config=config,
                client=client,
                profile=profile,
                strategy=active_strategy,
                use_gemini=use_gemini,
                allow_fallback_on_limit=allow_fallback_on_limit,
                known_website=row.existing_website,
                budget_controller=budget_controller,
                domain_cache_get=_domain_get,
                domain_cache_set=_domain_set,
            )

        if payload.get("provider") != "None (No public match)":
            if storage is not None and use_cache:
                ck = build_cache_key(
                    normalized_query=norm_q,
                    strategy=active_strategy or mode,
                    provider=mode,
                    requested_fields_hash=fields_hash,
                    profile_version=prof_ver,
                    tenant_scope=tenant_scope,
                )
                storage.set_cache(
                    cache_key=ck,
                    tenant_scope=tenant_scope,
                    profile_id=prof_id,
                    profile_version=prof_ver,
                    strategy=active_strategy or mode,
                    provider=mode,
                    requested_fields_hash=fields_hash,
                    normalized_query=norm_q,
                    source_provider=str(payload.get("source_provider") or payload.get("provider") or mode),
                    payload=payload,
                    ttl_days=ttl_days,
                    google_places_temp_hours=g_temp_hours,
                    place_id=str(payload.get("place_id") or ""),
                )
            elif legacy_cache is not None:
                legacy_key = f"{mode}::{query.lower()}"
                legacy_cache.set(legacy_key, payload)

        return primary_idx, dup_indices, payload, query

    def _stopped() -> bool:
        if should_stop and should_stop():
            return True
        if budget_controller is not None and budget_controller.stop_reason:
            return True
        return False

    if unique_work:
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = [executor.submit(_process, p_idx, row, d_idxs) for p_idx, row, d_idxs in unique_work]
            for future in as_completed(futures):
                if _stopped():
                    for pending in futures:
                        pending.cancel()
                    break
                p_idx, d_idxs, payload, query = future.result()
                primary_item = _merge_row_with_payload(rows[p_idx], payload, query, profile, do_fill_missing)
                _emit_immediate(p_idx, primary_item)
                for d_idx in d_idxs:
                    dup_payload = dict(payload)
                    dup_payload["provider"] = f"{payload.get('provider', '')} (Deduplicated)".strip()
                    dup_item = _merge_row_with_payload(rows[d_idx], dup_payload, query, profile, do_fill_missing)
                    _emit_immediate(d_idx, dup_item)

    return [item for item in ordered_results if item is not None]
