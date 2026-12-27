"""Unit tests for SQLite storage, composite cache keys, TTL, and Google Places ToS rules."""

from datetime import datetime, timedelta, timezone
import json

from src.storage import (
    CacheEntryModel,
    Storage,
    build_cache_key,
    normalize_cache_query,
)


def _make_store(tmp_path) -> Storage:
    return Storage(db_path=tmp_path / "test.db")


def test_composite_cache_key_separates_strategy_provider_and_fields():
    q = normalize_cache_query("Cinnamon Suppliers", "Matale", "lk")
    k_free = build_cache_key(
        normalized_query=q,
        strategy="free_only",
        provider="free_web",
        requested_fields_hash="aaa",
        profile_version="v1",
    )
    k_places = build_cache_key(
        normalized_query=q,
        strategy="google_places_first",
        provider="google_places",
        requested_fields_hash="aaa",
        profile_version="v1",
    )
    k_fields = build_cache_key(
        normalized_query=q,
        strategy="google_places_first",
        provider="google_places",
        requested_fields_hash="bbb",
        profile_version="v1",
    )
    assert len({k_free, k_places, k_fields}) == 3


def test_cache_ttl_expiry_and_no_match_not_cached(tmp_path):
    store = _make_store(tmp_path)
    try:
        ck = build_cache_key(
            normalized_query="samagi spice",
            strategy="serper_first",
            provider="serper",
            requested_fields_hash="h1",
            profile_version="v1",
        )
        store.set_cache(
            cache_key=ck,
            tenant_scope="shared",
            profile_id="spices_wholesale",
            profile_version="v1",
            strategy="serper_first",
            provider="serper",
            requested_fields_hash="h1",
            normalized_query="samagi spice",
            source_provider="Serper.dev",
            payload={"matched_name": "Samagi Spice", "provider": "Serper.dev"},
            ttl_days=7,
        )
        hit = store.get_cache(ck)
        assert hit is not None
        assert hit["matched_name"] == "Samagi Spice"
        assert hit["_cache_meta"]["policy_type"] == "standard"

        # Force expiry in DB and verify cache miss + purge
        with store.SessionLocal() as session:
            row = session.get(CacheEntryModel, ck)
            row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=5)
            session.commit()
        assert store.get_cache(ck) is None
        assert store.purge_expired_cache() == 1

        # No-match results must not be stored
        ck_none = ck + "_none"
        store.set_cache(
            cache_key=ck_none,
            tenant_scope="shared",
            profile_id="spices_wholesale",
            profile_version="v1",
            strategy="serper_first",
            provider="serper",
            requested_fields_hash="h1",
            normalized_query="unknown xyz",
            source_provider="None (No public match)",
            payload={"matched_name": "", "provider": "None (No public match)"},
        )
        assert store.get_cache(ck_none) is None
    finally:
        store.dispose()


def test_google_places_tos_keeps_place_id_and_expires_content(tmp_path):
    store = _make_store(tmp_path)
    try:
        ck = build_cache_key(
            normalized_query="flying ravana ella",
            strategy="google_places_first",
            provider="google_places",
            requested_fields_hash="h1",
            profile_version="v1",
        )
        store.set_cache(
            cache_key=ck,
            tenant_scope="default",
            profile_id="bsl_tours",
            profile_version="v1",
            strategy="google_places_first",
            provider="google_places",
            requested_fields_hash="h1",
            normalized_query="flying ravana ella",
            source_provider="Google Places API",
            payload={"matched_name": "Flying Ravana", "phone": "+94 77 111 2222", "provider": "Google Places API"},
            google_places_temp_hours=24,
            place_id="ChIJ123456789",
        )
        assert store.get_google_place_id(ck) == "ChIJ123456789"
        hit = store.get_cache(ck)
        assert hit is not None
        assert hit["_cache_meta"]["policy_type"] == "google_places_temp"

        # Expire temp content; place_id MUST survive purge!
        with store.SessionLocal() as session:
            row = session.get(CacheEntryModel, ck)
            row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            session.commit()
        assert store.purge_expired_cache() == 1
        assert store.get_cache(ck) is None
        assert store.get_google_place_id(ck) == "ChIJ123456789"
    finally:
        store.dispose()


def test_usage_ledger_and_manual_balance_deduction(tmp_path):
    store = _make_store(tmp_path)
    try:
        store.set_provider_balance("serper", starting_balance_credits=100, note="Dashboard snapshot")
        store.record_usage(
            tenant_id="default",
            job_id="j1",
            provider="serper",
            endpoint="search",
            units=3,
            credits=3,
            est_cost_usd=0.003,
            cache_hit=False,
        )
        store.record_usage(
            tenant_id="default",
            job_id="j1",
            provider="serper",
            endpoint="search",
            units=2,
            credits=0,
            est_cost_usd=0.0,
            cache_hit=True,
        )
        summary = store.get_usage_summary("default", job_id="j1")
        assert summary["total_credits"] == 3
        assert summary["total_cost_usd"] == 0.003
        assert summary["total_cache_hits"] == 2

        bal = store.get_provider_balances()["serper"]
        assert bal["starting_balance_credits"] == 100
        assert bal["used_credits_since_set"] == 3
        assert bal["remaining_credits"] == 97
    finally:
        store.dispose()


def test_import_legacy_json_cache_skips_google_places(tmp_path):
    store = _make_store(tmp_path)
    try:
        legacy_file = tmp_path / "lookup_cache.json"
        legacy_file.write_text(
            json.dumps(
                {
                    "serper::ella zipline": {"matched_name": "Flying Ravana", "provider": "Serper.dev"},
                    "google_places::ella rock": {"matched_name": "Ella Rock", "provider": "Google Places API"},
                }
            ),
            encoding="utf-8",
        )
        count = store.import_legacy_json_cache(legacy_file)
        assert count == 1
    finally:
        store.dispose()
