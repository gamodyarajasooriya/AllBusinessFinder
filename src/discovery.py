"""Discovery Mode: find businesses by keyword/category + area list without an input Excel."""

from __future__ import annotations

import re
from typing import Any

import httpx

from .excel_io import ActivityRow
from .extractors import normalize_company_name
from .guardrails import BudgetController
from .profiles import BusinessProfile
from .providers import (
    DEFAULT_HEADERS,
    SearchConfig,
    _domain_key,
    classify_url_type,
    search_duckduckgo_html,
    search_google_places,
    search_serper,
)


def discover_businesses(
    keyword: str,
    areas: list[str],
    *,
    profile: BusinessProfile,
    config: SearchConfig,
    strategy: str | None = None,
    max_results_per_area: int = 10,
    budget_controller: BudgetController | None = None,
) -> list[ActivityRow]:
    """Discover deduplicated candidate businesses for (keyword, area) pairs."""
    clean_kw = keyword.strip()
    if not clean_kw:
        return []
    target_areas = [a.strip() for a in areas if a.strip()] or [""]
    active_strategy = strategy or profile.default_strategy
    limit_each = max(1, min(int(max_results_per_area), 50))

    discovered: list[ActivityRow] = []
    seen_names: set[str] = set()
    seen_domains: set[str] = set()
    row_counter = 1

    def _add_candidate(name: str, area: str, phone: str = "", email: str = "", website: str = "") -> bool:
        nonlocal row_counter
        clean_name = name.strip()
        if not clean_name:
            return False
        norm_name = normalize_company_name(clean_name)
        dom = _domain_key(website) if website else ""
        if (norm_name and norm_name in seen_names) or (dom and dom in seen_domains):
            return False
        if norm_name:
            seen_names.add(norm_name)
        if dom:
            seen_domains.add(dom)
        discovered.append(
            ActivityRow(
                row_number=row_counter,
                area=area,
                activity=clean_name,
                duration="",
                group_size="",
                included=f"Discovered via '{clean_kw}'",
                page_path="",
                existing_phone=phone,
                existing_email=email,
                existing_website=website,
            )
        )
        row_counter += 1
        return True

    def _can_call(provider: str, endpoint: str) -> bool:
        return True if budget_controller is None else budget_controller.can_call(provider, endpoint)

    def _record(provider: str, endpoint: str, status_code: int | None = None) -> None:
        if budget_controller is not None:
            budget_controller.record_call(provider, endpoint, status_code=status_code)

    with httpx.Client(headers=DEFAULT_HEADERS) as client:
        for area in target_areas:
            if budget_controller is not None and budget_controller.stop_reason:
                break
            q_parts = [clean_kw]
            if area:
                q_parts.append(area)
            if profile.country_name and profile.country_name.lower() not in " ".join(q_parts).lower():
                q_parts.append(profile.country_name)
            query = " ".join(q_parts)

            added_here = 0
            cand = None

            if active_strategy == "google_places_first" and config.google_places_api_key and _can_call("google_places", "search_text"):
                try:
                    cand = search_google_places(
                        query,
                        config.google_places_api_key,
                        client,
                        config.request_timeout,
                        activity_name=clean_kw,
                        area=area,
                        profile=profile,
                    )
                    _record("google_places", "search_text", status_code=200)
                except httpx.HTTPError as exc:
                    code = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) and exc.response else None
                    _record("google_places", "search_text", status_code=code)

            if cand is None and active_strategy in ("serper_first", "cost_optimized", "google_places_first"):
                if active_strategy == "serper_first" and config.serper_api_key and _can_call("serper", "places"):
                    try:
                        cand = search_serper(
                            query,
                            config.serper_api_key,
                            client,
                            config.request_timeout,
                            activity_name=clean_kw,
                            area=area,
                            profile=profile,
                            include_places=True,
                            include_search=_can_call("serper", "search"),
                        )
                        _record("serper", "places", status_code=200)
                        if _can_call("serper", "search"):
                            _record("serper", "search", status_code=200)
                    except httpx.HTTPError as exc:
                        code = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) and exc.response else None
                        _record("serper", "places", status_code=code)

            if cand is None and active_strategy in ("free_only", "cost_optimized"):
                try:
                    cand = search_duckduckgo_html(
                        query,
                        client,
                        config.request_timeout,
                        activity_name=clean_kw,
                        area=area,
                        profile=profile,
                    )
                    _record("duckduckgo", "search", status_code=200)
                except httpx.HTTPError as exc:
                    code = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) and exc.response else None
                    _record("duckduckgo", "search", status_code=code)

            # If cost_optimized free search came back empty OR under-filled max_results_per_area, escalate to Serper
            def _is_non_company_result(r_name: str, r_web: str) -> bool:
                listicle_re = re.compile(
                    r"\b(?:the\s+best|best\s+[a-z][a-z\s&\-]{1,40}\s+in|top\s+\d+|guide\s+to|things\s+to\s+do|where\s+to\s+(?:eat|stay|buy)|updated\s+prices|vacation\s+rentals|accommodations?\s*&\s*villas|exporters?\s+list|suppliers?\s+list|directory|association)\b",
                    re.IGNORECASE,
                )
                kw_low = clean_kw.lower()
                if listicle_re.search(r_name):
                    # Allow only if user specifically searched for 'association' or 'directory'
                    if not any(w in kw_low for w in ("association", "directory", "list")):
                        return True
                if r_web:
                    u_type = classify_url_type(r_web, profile=profile)
                    if u_type in ("trusted_directory", "third_party_listing", "social_media"):
                        return True
                return False

            def _collect_from_candidate(candidate_obj: Any, current_added: int) -> int:
                if candidate_obj is None:
                    return current_added
                ranked_items: list[tuple[int, int, str, str, str, str]] = []
                if candidate_obj.name:
                    is_noise = _is_non_company_result(candidate_obj.name, candidate_obj.website)
                    has_contact_or_site = bool(candidate_obj.phone or candidate_obj.email or candidate_obj.website)
                    ranked_items.append(
                        (0 if has_contact_or_site else 1, 1 if is_noise else 0, candidate_obj.name, candidate_obj.phone, candidate_obj.email, candidate_obj.website)
                    )
                for alt in candidate_obj.alternatives:
                    if not alt.name:
                        continue
                    is_noise = _is_non_company_result(alt.name, alt.website)
                    is_places = "places" in (alt.source_type or "").lower() or "maps" in (alt.source_type or "").lower()
                    has_contact_or_site = bool(alt.phone or alt.email or alt.website)
                    rank_tier = 0 if is_places else (1 if has_contact_or_site else 2)
                    ranked_items.append((rank_tier, 1 if is_noise else 0, alt.name, alt.phone, alt.email, alt.website))

                ranked_items.sort(key=lambda item: (item[1], item[0]))
                for _s0, is_noise, r_name, r_ph, r_em, r_web in ranked_items:
                    if current_added >= limit_each:
                        break
                    if is_noise:
                        continue
                    if _add_candidate(r_name, area, r_ph, r_em, r_web):
                        current_added += 1
                return current_added

            added_here = _collect_from_candidate(cand, added_here)

            if added_here < limit_each and active_strategy == "cost_optimized" and config.serper_api_key and _can_call("serper", "places"):
                try:
                    serper_cand = search_serper(
                        query,
                        config.serper_api_key,
                        client,
                        config.request_timeout,
                        activity_name=clean_kw,
                        area=area,
                        profile=profile,
                        include_places=True,
                        include_search=_can_call("serper", "search"),
                    )
                    _record("serper", "places", status_code=200)
                    if _can_call("serper", "search"):
                        _record("serper", "search", status_code=200)
                    added_here = _collect_from_candidate(serper_cand, added_here)
                except httpx.HTTPError as exc:
                    code = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) and exc.response else None
                    _record("serper", "places", status_code=code)

    return discovered
