"""Unit tests for cost guardrails, circuit breakers, deduplication, and fill-missing-only pipeline."""

from src.excel_io import ActivityRow
from src.guardrails import BudgetController, JobLimits, estimate_job_cost
from src.pipeline import analyze_rows_for_estimate, enrich_activities
from src.profiles import load_profile
from src.providers import SearchConfig
from src.storage import Storage


def test_budget_controller_enforces_cap_and_circuit_breaker(tmp_path):
    store = Storage(db_path=tmp_path / "g.db")
    try:
        bc = BudgetController(
            tenant_id="default",
            job_id="j1",
            limits=JobLimits(max_budget_usd=0.05),
            storage=store,
            allow_fallback_on_limit=False,
        )
        assert bc.can_call("google_places", "search_text") is True
        bc.record_call("google_places", "search_text", status_code=200)
        # 1 call (~$0.035) consumed; 2nd would exceed $0.05 cap
        assert bc.can_call("google_places", "search_text") is False
        assert "Budget cap" in bc.stop_reason

        # Circuit breaker trips on HTTP 429
        bc2 = BudgetController(allow_fallback_on_limit=False)
        bc2.record_call("serper", "search", status_code=429)
        assert bc2.can_call("serper", "search") is False
        assert "serper" in bc2.snapshot()["disabled_providers"]
    finally:
        store.dispose()


def test_estimate_job_cost_subtracts_skips_dupes_cache_and_direct_scrapes():
    est = estimate_job_cost(
        total_rows=100,
        strategy="google_places_first",
        use_gemini="off",
        has_google_key=True,
        cached_rows=10,
        skipped_complete_rows=20,
        duplicate_rows=15,
        direct_scrape_rows=5,
    )
    assert est["rows_needing_search"] == 50
    assert est["estimated_calls"]["google_places"] == 50
    assert est["estimated_cost_usd"] > 0


def test_pipeline_dedupes_and_skips_already_complete_rows(tmp_path, monkeypatch):
    spices = load_profile("spices_wholesale")
    store = Storage(db_path=tmp_path / "p.db")
    calls = []

    def fake_lookup(query, activity_name, area, config, client, **kwargs):
        calls.append(activity_name)
        return {
            "matched_name": activity_name,
            "email": "info@hddes.com",
            "phone": "+94 11 243 8739",
            "address": "Colombo",
            "website": "https://hddes.com",
            "source_url": "https://hddes.com",
            "maps_url": "",
            "public_price": "",
            "currency": "",
            "price_notes": "",
            "provider": "Serper.dev",
            "source_provider": "serper",
            "place_id": "",
            "confidence": "High",
            "alternatives": [],
            "custom_fields": {"certifications": "ISO 22000"},
        }

    monkeypatch.setattr("src.pipeline.run_single_lookup", fake_lookup)
    try:
        rows = [
            ActivityRow(
                row_number=2,
                area="Matara",
                activity="Samagi Spice Exports",
                duration="",
                group_size="",
                included="",
                page_path="",
                existing_phone="+94 41 228 3426",
                existing_email="samagispices@gmail.com",
                existing_website="https://samagispice.com",
            ),
            ActivityRow(
                row_number=5,
                area="Colombo",
                activity="HDDES Extracts (Pvt) Ltd",
                duration="",
                group_size="",
                included="",
                page_path="",
            ),
            ActivityRow(
                row_number=89,
                area="",
                activity="H D D E S Extracts (Pvt) Ltd",
                duration="",
                group_size="",
                included="",
                page_path="",
            ),
        ]
        analysis = analyze_rows_for_estimate(
            rows,
            profile=spices,
            config=SearchConfig(),
            strategy="cost_optimized",
            storage=store,
        )
        assert analysis["skipped_complete_rows"] == 1
        assert analysis["duplicate_rows"] == 1

        results = enrich_activities(
            rows=rows,
            config=SearchConfig(),
            profile=spices,
            storage=store,
            strategy="cost_optimized",
            fill_missing_only=True,
            dedupe_rows=True,
        )
        assert len(results) == 3
        # Only HDDES looked up ONCE! Samagi skipped, duplicate merged!
        assert calls == ["HDDES Extracts (Pvt) Ltd"]
        assert results[0].provider == "Existing Data (Skipped)"
        assert results[0].phone == "+94 41 228 3426"
        assert results[0].needs_call is False
        assert results[1].email == "info@hddes.com"
        assert "Deduplicated" in results[2].provider
        assert results[2].phone == "+94 11 243 8739"
    finally:
        store.dispose()
