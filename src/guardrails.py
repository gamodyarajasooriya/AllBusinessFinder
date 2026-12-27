"""Cost guardrails, circuit breaker, usage accounting, and pre-run cost estimation."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
import threading
from typing import Any

from .profiles import get_unit_cost_usd, load_pricing_config
from .storage import Storage


CIRCUIT_BREAKER_STATUSES = {401, 402, 429}


@dataclass
class JobLimits:
    """Hard spending and API-call caps enforced during a single lookup job."""

    max_budget_usd: float | None = None
    max_calls_per_provider: dict[str, int] = field(default_factory=dict)
    max_gemini_calls: int | None = None
    max_rows: int = 0


class BudgetController:
    """Thread-safe runtime guardrail tracking spend, caps, circuit breakers, and ledger writes."""

    def __init__(
        self,
        *,
        tenant_id: str = "default",
        job_id: str | None = None,
        limits: JobLimits | None = None,
        pricing_config: dict[str, Any] | None = None,
        storage: Storage | None = None,
        allow_fallback_on_limit: bool = True,
    ) -> None:
        self.tenant_id = tenant_id
        self.job_id = job_id
        self.limits = limits or JobLimits()
        self.pricing = pricing_config if pricing_config is not None else load_pricing_config()
        self.storage = storage
        self.allow_fallback_on_limit = allow_fallback_on_limit

        self._lock = threading.Lock()
        self._calls: dict[str, int] = defaultdict(int)
        self._credits: dict[str, int] = defaultdict(int)
        self._cache_hits: dict[str, int] = defaultdict(int)
        self._cost_usd: float = 0.0
        self._disabled: dict[str, str] = {}
        self._active_provider: str = ""
        self._stop_reason: str = ""

    def set_active_provider(self, label: str) -> None:
        with self._lock:
            self._active_provider = label

    @property
    def stop_reason(self) -> str:
        with self._lock:
            return self._stop_reason

    @property
    def budget_exhausted(self) -> bool:
        with self._lock:
            if self.limits.max_budget_usd is None:
                return False
            return self._cost_usd >= self.limits.max_budget_usd

    def _credits_for(self, provider: str, endpoint: str) -> int:
        ep = ((self.pricing.get("providers") or {}).get(provider) or {}).get(endpoint) or {}
        try:
            return int(ep.get("credits_per_call", 0))
        except (TypeError, ValueError):
            return 0

    def can_call(self, provider: str, endpoint: str) -> bool:
        """Check whether calling (provider, endpoint) is allowed under active limits and breakers."""
        unit_cost = get_unit_cost_usd(provider, endpoint, self.pricing)
        with self._lock:
            if provider in self._disabled:
                return False
            if unit_cost > 0.0:
                if self.limits.max_budget_usd is not None and (self._cost_usd + unit_cost) > self.limits.max_budget_usd:
                    if not self.allow_fallback_on_limit:
                        self._stop_reason = (
                            f"Budget cap reached (${self._cost_usd:.4f} / ${self.limits.max_budget_usd:.4f})"
                        )
                    return False
                prov_cap = self.limits.max_calls_per_provider.get(provider)
                if prov_cap is not None and self._calls[provider] >= prov_cap:
                    if not self.allow_fallback_on_limit:
                        self._stop_reason = f"Call cap reached for {provider} ({self._calls[provider]}/{prov_cap})"
                    return False
                if provider == "gemini" and self.limits.max_gemini_calls is not None:
                    if self._calls["gemini"] >= self.limits.max_gemini_calls:
                        return False
            return True

    def record_call(
        self,
        provider: str,
        endpoint: str,
        *,
        status_code: int | None = None,
        cache_hit: bool = False,
        note: str = "",
    ) -> None:
        """Record an API/scrape/cache event, trip circuit breakers on 401/402/429, and persist ledger row."""
        unit_cost = 0.0 if cache_hit else get_unit_cost_usd(provider, endpoint, self.pricing)
        credits = 0 if cache_hit else self._credits_for(provider, endpoint)
        if not cache_hit and status_code is not None and status_code >= 400:
            # Failed auth/quota responses generally don't consume credits
            if status_code in (401, 402, 429):
                unit_cost = 0.0
                credits = 0

        with self._lock:
            if cache_hit:
                self._cache_hits[provider] += 1
            else:
                self._calls[provider] += 1
                self._credits[provider] += credits
                self._cost_usd += unit_cost
                if status_code in CIRCUIT_BREAKER_STATUSES and provider not in ("duckduckgo", "nominatim", "website_scrape"):
                    reason = f"HTTP {status_code}"
                    self._disabled[provider] = reason
                    if not self.allow_fallback_on_limit and not self._stop_reason:
                        self._stop_reason = f"{provider} disabled ({reason}) in strict mode"

        if self.storage is not None:
            self.storage.record_usage(
                tenant_id=self.tenant_id,
                job_id=self.job_id,
                provider=provider,
                endpoint=endpoint,
                units=1,
                credits=credits,
                est_cost_usd=unit_cost,
                cache_hit=cache_hit,
                status_code=status_code,
                note=note,
            )

    def snapshot(self) -> dict[str, Any]:
        """Return a thread-safe live summary of job spend, calls, cache hits, and tripped breakers."""
        with self._lock:
            return {
                "active_provider": self._active_provider,
                "total_cost_usd": round(self._cost_usd, 6),
                "total_credits": sum(self._credits.values()),
                "total_calls": sum(self._calls.values()),
                "total_cache_hits": sum(self._cache_hits.values()),
                "calls_by_provider": dict(self._calls),
                "credits_by_provider": dict(self._credits),
                "disabled_providers": dict(self._disabled),
                "max_budget_usd": self.limits.max_budget_usd,
                "stop_reason": self._stop_reason,
                "budget_warning": bool(
                    self.limits.max_budget_usd is not None
                    and self.limits.max_budget_usd > 0
                    and (self._cost_usd / self.limits.max_budget_usd) >= 0.8
                ),
            }


def estimate_job_cost(
    *,
    total_rows: int,
    strategy: str,
    use_gemini: str = "if_missing",
    has_google_key: bool = False,
    has_serper_key: bool = False,
    has_gemini_key: bool = False,
    cached_rows: int = 0,
    skipped_complete_rows: int = 0,
    duplicate_rows: int = 0,
    direct_scrape_rows: int = 0,
    max_alt_scrapes: int = 3,
    pricing_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Estimate API calls, credits, and USD cost before starting a job."""
    pricing = pricing_config if pricing_config is not None else load_pricing_config()
    rows_needing_search = max(
        0,
        total_rows - cached_rows - skipped_complete_rows - duplicate_rows - direct_scrape_rows,
    )
    rows_needing_extract = max(0, total_rows - cached_rows - skipped_complete_rows - duplicate_rows)

    est_calls: dict[str, int] = {
        "google_places": 0,
        "serper_search": 0,
        "serper_places": 0,
        "gemini": 0,
        "duckduckgo": 0,
        "website_scrape": rows_needing_extract * (1 + max(0, min(max_alt_scrapes, 4))),
    }
    warnings: list[str] = []

    if strategy == "google_places_first":
        if has_google_key:
            est_calls["google_places"] = rows_needing_search
        else:
            warnings.append("Google Places API key is not configured — this strategy cannot call Google Places.")
    elif strategy == "serper_first":
        if has_serper_key:
            est_calls["serper_search"] = rows_needing_search
            # Assume up to ~50% of rows need a follow-up /places call for phone/address
            est_calls["serper_places"] = round(rows_needing_search * 0.5)
        else:
            warnings.append("Serper.dev API key is not configured — will fall back to free search.")
            est_calls["duckduckgo"] = rows_needing_search
    elif strategy == "cost_optimized":
        est_calls["duckduckgo"] = rows_needing_search
        if has_serper_key:
            # Estimate ~35% of rows fall through from free DDG to Serper /search
            est_calls["serper_search"] = round(rows_needing_search * 0.35)
    else:
        # free_only
        est_calls["duckduckgo"] = rows_needing_search

    if use_gemini == "if_missing" and has_gemini_key:
        # Conservative estimate: ~40% of looked-up rows still miss a field and trigger Gemini
        est_calls["gemini"] = round(rows_needing_extract * 0.4)
    elif use_gemini == "if_missing" and not has_gemini_key:
        warnings.append("Gemini API key is not set — AI extraction will be skipped.")

    est_cost = (
        est_calls["google_places"] * get_unit_cost_usd("google_places", "search_text", pricing)
        + est_calls["serper_search"] * get_unit_cost_usd("serper", "search", pricing)
        + est_calls["serper_places"] * get_unit_cost_usd("serper", "places", pricing)
        + est_calls["gemini"] * get_unit_cost_usd("gemini", "extract", pricing)
    )
    est_credits = est_calls["serper_search"] + est_calls["serper_places"]

    return {
        "strategy": strategy,
        "total_rows": total_rows,
        "cached_rows": cached_rows,
        "skipped_complete_rows": skipped_complete_rows,
        "duplicate_rows": duplicate_rows,
        "direct_scrape_rows": direct_scrape_rows,
        "rows_needing_search": rows_needing_search,
        "estimated_calls": est_calls,
        "estimated_serper_credits": est_credits,
        "estimated_cost_usd": round(est_cost, 6),
        "currency": pricing.get("currency", "USD"),
        "warnings": warnings,
    }
