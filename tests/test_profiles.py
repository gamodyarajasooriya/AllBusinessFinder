"""Unit tests for business profile configs, validation, completion rules, and pricing."""

import json
from pathlib import Path
import pytest

from src.profiles import (
    get_default_profile,
    get_unit_cost_usd,
    list_profiles,
    load_pricing_config,
    load_profile,
    profile_from_dict,
)


def test_list_profiles_loads_starter_templates():
    profiles = {p.profile_id: p for p in list_profiles()}
    assert {"bsl_tours", "airbnb_stays", "spices_wholesale"} <= set(profiles.keys())


def test_bsl_tours_profile_preserves_legacy_rules():
    p = get_default_profile()
    assert p.profile_id == "bsl_tours"
    assert "bestsrilankatours.com" in p.search.excluded_domains
    assert "per night" in p.extraction.price_exclude_noise
    assert p.phone_country_only is True
    assert p.completion.mode == "contact_and_price"
    assert p.export.use_legacy_bsl_layout is True

    assert p.evaluate_status(has_phone=True, has_email=False, has_website=True, has_price=True) == (
        "Found (Contact + Price)",
        False,
    )
    assert p.evaluate_status(has_phone=True, has_email=False, has_website=True, has_price=False) == (
        "Partial (Contact Only)",
        True,
    )


def test_airbnb_profile_allows_per_night_and_higher_villa_rates():
    p = load_profile("airbnb_stays")
    assert "per night" in p.extraction.price_context_keywords
    assert "per night" not in p.extraction.price_exclude_noise
    assert p.extraction.max_fx_price >= 1000
    assert any(cf.key == "nightly_rate" for cf in p.extraction.custom_fields)


def test_spices_profile_supports_b2b_without_price_and_trusted_dirs():
    p = load_profile("spices_wholesale")
    assert "spice" not in p.search.generic_place_words
    assert "srilankabusiness.com" in p.search.trusted_directory_domains
    assert "dea.gov.lk" in p.search.trusted_directory_domains
    assert p.completion.mode == "phone_and_digital"

    # Complete with Phone + Email even with no price
    status, needs_action = p.evaluate_status(
        has_phone=True,
        has_email=True,
        has_website=False,
        has_price=False,
    )
    assert status == "Complete (Phone + Email/Site)"
    assert needs_action is False

    # Missing phone is still incomplete
    _, needs_action_no_phone = p.evaluate_status(
        has_phone=False,
        has_email=True,
        has_website=True,
        has_price=False,
    )
    assert needs_action_no_phone is True


def test_profile_version_changes_when_rules_change():
    raw = json.loads(Path("profiles/spices_wholesale.json").read_text(encoding="utf-8"))
    p1 = profile_from_dict(raw)
    raw["max_alt_scrapes"] = 1
    p2 = profile_from_dict(raw)
    assert p1.profile_version != p2.profile_version


def test_invalid_default_strategy_raises():
    with pytest.raises(ValueError):
        profile_from_dict({"profile_id": "bad", "default_strategy": "nonexistent"})


def test_pricing_config_loads_costs():
    pricing = load_pricing_config()
    assert pricing["currency"] == "USD"
    assert get_unit_cost_usd("google_places", "search_text", pricing) > 0
    assert get_unit_cost_usd("serper", "search", pricing) > 0
    assert get_unit_cost_usd("duckduckgo", "search", pricing) == 0.0
    assert get_unit_cost_usd("website_scrape", "fetch", pricing) == 0.0
