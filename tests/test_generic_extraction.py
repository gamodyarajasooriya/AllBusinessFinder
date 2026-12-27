"""Unit tests for profile-driven extraction, B2B fields, deduplication, and search strategies."""

from unittest.mock import MagicMock

import httpx

from src.extractors import (
    extract_certifications,
    extract_from_html,
    extract_prices,
    normalize_company_name,
    split_multi_value_cell,
)
from src.profiles import load_profile
from src.providers import CandidateResult, _is_aggregator, run_single_lookup, verify_gemini_grounding


def test_normalize_company_name_matches_duplicates():
    assert normalize_company_name("HDDES Extracts (Pvt) Ltd") == normalize_company_name("H D D E S Extracts (Pvt) Ltd")
    assert normalize_company_name("World Wide Commodities (Pvt) Ltd") == normalize_company_name("Worldwide Commodities (Pvt) Ltd")
    assert normalize_company_name("Nihal Shantha and Sons") == normalize_company_name("Nihal Shantha & Sons (Pvt) Ltd")


def test_split_multi_value_cell_handles_combined_email_and_website():
    parsed = split_multi_value_cell("samagispices@gmail.com / samagispice.com")
    assert parsed["emails"] == ["samagispices@gmail.com"]
    assert parsed["websites"] == ["https://samagispice.com"]

    phones = split_multi_value_cell("+94 41-2283426 / +94 77 318 7232", sri_lanka_only=True)
    assert len(phones["phones"]) == 2


def test_airbnb_profile_extracts_per_night_and_high_villa_price():
    airbnb = load_profile("airbnb_stays")
    bsl = load_profile("bsl_tours")
    text = "Luxury private villa rate is $850 per night for entire villa in Galle."

    assert extract_prices(text, profile=bsl) == []
    hits = extract_prices(text, profile=airbnb)
    assert any(amt == "850" and curr == "USD" for amt, curr, _ in hits)


def test_spices_profile_certifications_and_trusted_directory():
    spices = load_profile("spices_wholesale")
    html = """
    <html><body>
      <p>Certified BRCGS, FSSC 22000, USDA Organic, EU Organic, Halal exporter.</p>
      <p>Email: export@ceyloncinnamon.lk | Tel: +94 41 228 3426</p>
    </body></html>
    """
    data, _ = extract_from_html("https://ceyloncinnamon.lk", html, profile=spices)
    assert "BRCGS" in data.custom_fields["certifications"]
    assert "FSSC 22000" in data.custom_fields["certifications"]
    assert "USDA Organic" in data.custom_fields["certifications"]
    assert "Halal" in data.custom_fields["certifications"]
    assert "BRC" not in extract_certifications("BRCGS certified").copy()
    assert _is_aggregator("https://www.srilankabusiness.com/exporters-directory/", profile=spices) is False


def test_direct_website_shortcut_skips_search_apis(monkeypatch):
    spices = load_profile("spices_wholesale")
    called = {"serper": False, "places": False, "ddg": False}
    monkeypatch.setattr("src.providers.search_serper", lambda *a, **kw: called.__setitem__("serper", True))
    monkeypatch.setattr("src.providers.search_google_places", lambda *a, **kw: called.__setitem__("places", True))
    monkeypatch.setattr("src.providers.search_duckduckgo_html", lambda *a, **kw: called.__setitem__("ddg", True))

    fake_resp = MagicMock(spec=httpx.Response)
    fake_resp.status_code = 200
    fake_resp.headers = {"content-type": "text/html"}
    fake_resp.url = "https://lbspices.com/"
    fake_resp.text = "<html><body><p>Call +94 11 243 1234 or mail sales@lbspices.com. ISO 22000 certified.</p></body></html>"

    client = MagicMock(spec=httpx.Client)
    client.get.return_value = fake_resp

    from src.providers import SearchConfig

    cfg = SearchConfig(serper_api_key="key", google_places_api_key="gkey", scrape_websites=True)
    out = run_single_lookup(
        query="L B Spices Trading Sri Lanka",
        activity_name="L B Spices Trading",
        area="",
        config=cfg,
        client=client,
        profile=spices,
        strategy="google_places_first",
        known_website="https://lbspices.com/",
    )
    assert called == {"serper": False, "places": False, "ddg": False}
    assert out["provider"] == "Direct Website Scrape"
    assert out["email"] == "sales@lbspices.com"
    assert "ISO 22000" in out["custom_fields"]["certifications"]


def test_google_places_strict_mode_does_not_fallback_to_free(monkeypatch):
    spices = load_profile("spices_wholesale")
    ddg_called = {"hit": False}
    monkeypatch.setattr("src.providers.search_google_places", lambda *a, **kw: None)
    monkeypatch.setattr("src.providers.search_duckduckgo_html", lambda *a, **kw: ddg_called.__setitem__("hit", True))

    from src.providers import SearchConfig

    client = MagicMock(spec=httpx.Client)
    cfg = SearchConfig(google_places_api_key="gkey", scrape_websites=False)
    out = run_single_lookup(
        query="Unknown Spice Co",
        activity_name="Unknown Spice Co",
        area="",
        config=cfg,
        client=client,
        profile=spices,
        strategy="google_places_first",
        allow_fallback_on_limit=False,
    )
    assert ddg_called["hit"] is False
    assert out["provider"] == "None (No public match)"


def test_verify_gemini_grounding_checks_custom_fields():
    spices = load_profile("spices_wholesale")
    source_text = "Managing Director: Hasitha Wijesinghe. Main products: True Ceylon Cinnamon and Black Pepper."
    ai = {
        "matched_name": "",
        "email": "",
        "phone": "",
        "address": "",
        "contact_person": "Hasitha Wijesinghe",
        "main_products": "True Ceylon Cinnamon, Black Pepper",
        "certifications": "MadeUpCert 999",
    }
    out = verify_gemini_grounding(ai, source_text, profile=spices)
    assert out["custom_fields"]["contact_person"] == "Hasitha Wijesinghe"
    assert "Cinnamon" in out["custom_fields"]["main_products"]
    assert "certifications" not in out["custom_fields"]

    # List values returned by AI are formatted as clean comma-separated strings
    ai_list = {"main_products": ["8 bedrooms villa", "private pool"]}
    out_list = verify_gemini_grounding(ai_list, "8 bedrooms villa with private pool", profile=spices)
    assert out_list["custom_fields"]["main_products"] == "8 bedrooms villa, private pool"


def test_directory_extraction_strips_footer_and_blocks_operator_email():
    spices = load_profile("spices_wholesale")
    html = """
    <html><body>
      <header><a href="/contact">Contact EDB</a><p>edb@edb.gov.lk +94 11 230 0705</p></header>
      <main>
        <h1>A S Chatoor &amp; Co. Ltd</h1>
        <p>Address: No. 123, Armour Street, Colombo 12, Sri Lanka</p>
        <p>Tel: +94 11 243 9999 | Email: sales@aschatoor.lk</p>
      </main>
      <footer><p>Sri Lanka Export Development Board, edb@edb.gov.lk, +94 11 230 0715</p></footer>
    </body></html>
    """
    data, links = extract_from_html(
        "https://www.srilankabusiness.com/exporters-directory/company-profiles/a-s-chatoor-co-ltd/",
        html,
        profile=spices,
        is_directory=True,
        exclude_email_domains=("edb.gov.lk", "srilankabusiness.com"),
    )
    assert links == []
    assert data.emails == ["sales@aschatoor.lk"]
    assert data.phones == ["+94 11 243 9999"]


def test_directory_domain_is_not_cached_across_companies(monkeypatch):
    from src.providers import WebsiteScraper, _scrape_with_domain_cache

    spices = load_profile("spices_wholesale")
    cache_calls = {"get": 0, "set": 0}

    def fake_get(_dom):
        cache_calls["get"] += 1
        return {"emails": ["wrong@company.lk"], "phones": ["+94 11 000 1111"]}

    def fake_set(_dom, _payload):
        cache_calls["set"] += 1

    fake_resp = MagicMock(spec=httpx.Response)
    fake_resp.status_code = 200
    fake_resp.headers = {"content-type": "text/html"}
    fake_resp.url = "https://www.srilankabusiness.com/exporters-directory/company-profiles/ceylon-eco-spices/"
    fake_resp.text = "<html><body><main><h1>Ceylon Eco Spices</h1><p>Email: info@ceylonecospices.com Tel: +94 11 278 4444</p></main></body></html>"

    client = MagicMock(spec=httpx.Client)
    client.get.return_value = fake_resp

    data, _ = _scrape_with_domain_cache(
        WebsiteScraper(max_subpages=1),
        fake_resp.url,
        client,
        spices,
        fake_get,
        fake_set,
        None,
    )
    assert cache_calls == {"get": 0, "set": 0}
    assert data.emails == ["info@ceylonecospices.com"]


def test_verify_gemini_grounding_normalizes_multi_phone_with_parenthesized_zero():
    spices = load_profile("spices_wholesale")
    src = "Contact L B Spices on +94 (0)11 2385917, (0)11 2385918 or info@lbspices.com"
    ai = {"phone": "+94 (0)11 2385917, (0)11 2385918", "email": "info@lbspices.com"}
    out = verify_gemini_grounding(ai, src, profile=spices)
    assert out["phone"] == "+94 11 238 5917; +94 11 238 5918"


def test_b2b_profile_skips_gemini_when_core_contacts_exist(monkeypatch):
    from src.providers import SearchConfig

    spices = load_profile("spices_wholesale")
    gemini_called = {"hit": False}
    monkeypatch.setattr(
        "src.providers.extract_with_gemini",
        lambda *a, **kw: gemini_called.__setitem__("hit", True),
    )

    fake_resp = MagicMock(spec=httpx.Response)
    fake_resp.status_code = 200
    fake_resp.headers = {"content-type": "text/html"}
    fake_resp.url = "https://lbspices.com/"
    fake_resp.text = (
        "<html><body><p>No. 220, Old Moor Street, Colombo, Sri Lanka. "
        "Call +94 11 238 5917 or info@lbspices.com</p></body></html>"
    )
    client = MagicMock(spec=httpx.Client)
    client.get.return_value = fake_resp

    cfg = SearchConfig(gemini_api_key="fake-key", scrape_websites=True)
    out = run_single_lookup(
        query="L B Spices",
        activity_name="L B Spices",
        area="Colombo",
        config=cfg,
        client=client,
        profile=spices,
        known_website="https://lbspices.com/",
    )
    assert gemini_called["hit"] is False
    assert out["email"] == "info@lbspices.com"
    assert out["phone"] == "+94 11 238 5917"
    assert "Colombo" in out["address"]


def test_junk_sentry_subdomain_and_hex_emails_rejected():
    from src.extractors import _is_valid_email

    assert _is_valid_email("3206479cac1647c5806f9bd73b0c506b@sentry2.panjiva.com") is False
    assert _is_valid_email("abcdef0123456789abcdef0123456789@example.lk") is False
    assert _is_valid_email("export@realspices.lk") is True


def test_clean_tracking_params_strips_srsltid_and_utm():
    from src.providers import _clean_tracking_params

    dirty = "https://ancientnutra.com/?srsltid=AY6E962&utm_source=google&product=cinnamon"
    assert _clean_tracking_params(dirty) == "https://ancientnutra.com/?product=cinnamon"
    clean = "https://ancientnutra.com/?srsltid=AY6E962"
    assert _clean_tracking_params(clean) == "https://ancientnutra.com/"


def test_direct_website_shortcut_falls_back_to_search_when_empty(monkeypatch):
    from src.providers import SearchConfig

    spices = load_profile("spices_wholesale")
    empty_resp = MagicMock(spec=httpx.Response)
    empty_resp.status_code = 200
    empty_resp.headers = {"content-type": "text/html"}
    empty_resp.url = "https://plantlipids.com/"
    empty_resp.text = "<html><body><div>JS app loading...</div></body></html>"

    client = MagicMock(spec=httpx.Client)
    client.get.return_value = empty_resp

    search_cand = CandidateResult(
        name="Plant Lipids Lanka",
        phone="+94 33 227 3333",
        email="info@plantlipids.lk",
        address="Meerigama",
        website="https://www.srilankabusiness.com/exporters-directory/plant-lipids/",
        provider="Serper.dev",
    )
    monkeypatch.setattr("src.providers.search_serper", lambda *a, **kw: search_cand)
    monkeypatch.setattr("src.providers.search_duckduckgo_html", lambda *a, **kw: None)

    cfg = SearchConfig(serper_api_key="fake", scrape_websites=True)
    out = run_single_lookup(
        query="Plant Lipids Lanka Sri Lanka",
        activity_name="Plant Lipids Lanka",
        area="",
        config=cfg,
        client=client,
        profile=spices,
        strategy="serper_first",
        known_website="https://plantlipids.com/",
    )
    assert out["phone"] == "+94 33 227 3333"
    assert out["email"] == "info@plantlipids.lk"
    assert out["website"] == "https://plantlipids.com/"
    assert out["provider"] == "Serper.dev"


def test_classify_url_type_is_generic_across_industries():
    from src.providers import classify_url_type

    spices = load_profile("spices_wholesale")
    airbnb = load_profile("airbnb_stays")

    assert classify_url_type("https://ceylonecospices.com/about/", profile=spices) == "official_website"
    assert classify_url_type("https://www.srilankabusiness.com/exporters-directory/x/", profile=spices) == "trusted_directory"
    assert classify_url_type("https://www.sltda.gov.lk/listing/villa", profile=airbnb) == "trusted_directory"
    assert classify_url_type("https://panjiva.com/Subash-Food-Pvt-Ltd/123", profile=spices) == "third_party_listing"
    assert classify_url_type("https://www.volza.com/company-profile/x/", profile=spices) == "third_party_listing"
    assert classify_url_type("https://www.yelp.com/biz/acme-logistics", profile=airbnb) == "third_party_listing"
    assert classify_url_type("https://www.youtube.com/@CeylonAgri", profile=spices) == "social_media"
    assert classify_url_type("https://www.facebook.com/somevilla", profile=airbnb) == "social_media"
    # Generic path-pattern detection works even for unknown domains across industries
    assert classify_url_type("https://unknown-b2b-portal.example/supplier/acme-tea", profile=spices) == "third_party_listing"
    assert classify_url_type("https://unknown-mall.example/store/ella-villa", profile=airbnb) == "third_party_listing"
    assert classify_url_type("https://www.go4worldbusiness.com/member/view/123/x.html", profile=spices) == "third_party_listing"
    assert classify_url_type("https://rainbowpages.lk/business/synthite-lanka-pvt-ltd", profile=spices) == "third_party_listing"
    assert classify_url_type("https://www.google.lk/travel/hotels/Badulla/entity/abc", profile=airbnb) == "third_party_listing"
    assert classify_url_type("https://www.villa-finder.com/en/ella", profile=airbnb) == "third_party_listing"
    assert spices.phone_country_only is True


def test_repeated_digit_dummy_phones_rejected():
    from src.extractors import _normalize_phone

    assert _normalize_phone("+94 33 333 3333") == ""
    assert _normalize_phone("0777777777") == ""
    assert _normalize_phone("+94 77 242 1121") == "+94 77 242 1121"


def test_official_website_beats_trusted_directory_and_rejects_unrelated_social():
    from src.providers import search_serper

    spices = load_profile("spices_wholesale")
    client = MagicMock(spec=httpx.Client)
    places_resp = MagicMock(spec=httpx.Response)
    places_resp.status_code = 200
    places_resp.json.return_value = {"places": []}
    search_resp = MagicMock(spec=httpx.Response)
    search_resp.status_code = 200
    search_resp.raise_for_status.return_value = None
    search_resp.json.return_value = {
        "organic": [
            {
                "title": "Ceylon Eco Spices - EDB",
                "link": "https://www.srilankabusiness.com/exporters-directory/company-profiles/ceylon-eco-spices-pvt-ltd/",
                "snippet": "Organic spice exporter in Sri Lanka.",
            },
            {
                "title": "About - Ceylon Eco Spices",
                "link": "https://ceylonecospices.com/about/",
                "snippet": "Official website of Ceylon Eco Spices.",
            },
            {
                "title": "Ceylon Agri Channel - YouTube",
                "link": "https://www.youtube.com/@CeylonAgri",
                "snippet": "Farming videos.",
            },
        ]
    }
    client.post.side_effect = [search_resp]

    res = search_serper(
        "Ceylon Eco Spices Sri Lanka",
        "fake",
        client,
        activity_name="Ceylon Eco Spices (Pvt) Ltd",
        area="",
        profile=spices,
        include_places=False,
        include_search=True,
    )
    assert res is not None
    # Official domain MUST beat EDB trusted directory!
    assert res.website == "https://ceylonecospices.com/about/"
    alt_types = {a.source_url: a.source_type for a in res.alternatives}
    assert any("srilankabusiness.com" in u and t == "Trusted Directory" for u, t in alt_types.items())
    # Unrelated YouTube channel must NOT be attached
    assert all("youtube.com" not in u for u in res.extra_urls)


def test_confidence_never_high_for_third_party_or_unmatched_social(monkeypatch):
    from src.providers import SearchConfig

    spices = load_profile("spices_wholesale")
    fake_cand = CandidateResult(
        name="Subash Food Pvt Ltd",
        email="sales@realdomain.lk",
        website="",
        source_url="https://panjiva.com/Subash-Food-Pvt-Ltd/62833082",
        provider="Serper.dev",
    )
    monkeypatch.setattr("src.providers.search_serper", lambda *a, **kw: fake_cand)
    monkeypatch.setattr("src.providers.search_duckduckgo_html", lambda *a, **kw: None)

    client = MagicMock(spec=httpx.Client)
    cfg = SearchConfig(serper_api_key="fake", scrape_websites=False)
    out = run_single_lookup(
        query="Subash Food Sri Lanka",
        activity_name="Subash Food (Pvt) Ltd",
        area="",
        config=cfg,
        client=client,
        profile=spices,
        strategy="serper_first",
    )
    assert out["source_type"] == "Third-Party Listing"
    assert out["confidence"] == "Medium"  # NEVER High without official website!


def test_price_context_rejects_duration_and_night_safari_mismatches():
    from src.providers import _price_matches_query_context

    assert _price_matches_query_context("Polonnaruwa Full-Day Trip", "Cycling Tour 3 h Ticket $ 8") is False
    assert _price_matches_query_context("Half-Day Highlights Run", "Night Safari Party size $245") is False
    assert _price_matches_query_context("Wilpattu Night Safari", "Night Safari Party size $245") is True
    assert _price_matches_query_context("Polonnaruwa Full-Day Trip", "Full day private tour USD 160 per person") is True


def test_snippet_price_is_tagged_as_reference_and_never_high_confidence(monkeypatch):
    from src.providers import SearchConfig

    bsl = load_profile("bsl_tours")
    fake_cand = CandidateResult(
        name="Eranda Upamal Photography",
        phone="+94 76 675 9562",
        website="https://www.erandaupamalphotography.com/",
        source_url="https://www.erandaupamalphotography.com/",
        snippet="THE TOP 10 Anuradhapura Photography Tours (Prices from $36): Localgrapher network.",
        provider="Serper.dev",
    )
    monkeypatch.setattr("src.providers.search_serper", lambda *a, **kw: fake_cand)

    # Website itself has contact info but NO price
    site_resp = MagicMock(spec=httpx.Response)
    site_resp.status_code = 200
    site_resp.headers = {"content-type": "text/html"}
    site_resp.url = "https://www.erandaupamalphotography.com/"
    site_resp.text = "<html><body><p>Eranda Upamal Photography. Call +94 76 675 9562.</p></body></html>"

    client = MagicMock(spec=httpx.Client)
    client.get.return_value = site_resp
    cfg = SearchConfig(serper_api_key="fake", scrape_websites=True)
    out = run_single_lookup(
        query="Portrait & Pilgrim Photography Session Anuradhapura",
        activity_name="Portrait & Pilgrim Photography Session",
        area="Anuradhapura",
        config=cfg,
        client=client,
        profile=bsl,
        strategy="serper_first",
    )
    assert out["public_price"] == "36"
    assert out["price_source"] == "search_snippet"
    assert out["price_notes"].startswith("[Reference snippet]")
    # Must NOT be High confidence when price came from a different site's snippet!
    assert out["confidence"] == "Medium"


def test_classify_third_party_booking_portals_vs_official_hotel_dining():
    from src.providers import classify_url_type

    spices = load_profile("spices_wholesale")
    assert classify_url_type("https://www.opentable.com/r/sunsetblu-hilton-colombo", profile=spices) == "third_party_listing"
    assert classify_url_type("https://wanderlog.com/place/details/2615104/marinate", profile=spices) == "third_party_listing"
    assert classify_url_type("https://www.byobsl.com/restaurant/cafe-nuwara", profile=spices) == "third_party_listing"
    assert classify_url_type("https://ceylonxo.lk/dining/kandy/restaurants/fab-ceylon-grand", profile=spices) == "third_party_listing"
    assert classify_url_type("https://www.kindnessmedia.co/vegan-business/organica", profile=spices) == "third_party_listing"
    # Official hotel/restaurant dining pages must remain official_website
    assert classify_url_type("https://www.cinnamonhotels.com/cinnamongrandcolombo/dining/lagoon.html", profile=spices) == "official_website"
    assert classify_url_type("https://www.hiltoncolombo1.com/restaurant/graze-kitchen", profile=spices) == "official_website"


def test_rejects_foreign_or_portal_email_from_gemini_or_fallback(monkeypatch):
    from src.providers import SearchConfig

    spices = load_profile("spices_wholesale")
    fake_cand = CandidateResult(
        name="The Lagoon",
        website="https://www.cinnamonhotels.com/cinnamongrandcolombo/dining/lagoon.html",
        source_url="https://www.cinnamonhotels.com/cinnamongrandcolombo/dining/lagoon.html",
        snippet="The Lagoon Colombo. Contact maldives@resortlife.travel or info@insidekandy.com",
        provider="Serper.dev",
    )
    monkeypatch.setattr("src.providers.search_serper", lambda *a, **kw: fake_cand)
    monkeypatch.setattr(
        "src.providers.extract_with_gemini",
        lambda *a, **kw: {"matched_name": "The Lagoon", "email": "maldives@resortlife.travel", "phone": "", "address": ""},
    )

    site_resp = MagicMock(spec=httpx.Response)
    site_resp.status_code = 200
    site_resp.headers = {"content-type": "text/html"}
    site_resp.url = "https://www.cinnamonhotels.com/cinnamongrandcolombo/dining/lagoon.html"
    site_resp.text = "<html><body><h1>The Lagoon</h1><p>Seafood restaurant at Cinnamon Grand Colombo.</p></body></html>"

    client = MagicMock(spec=httpx.Client)
    client.get.return_value = site_resp
    cfg = SearchConfig(serper_api_key="fake", gemini_api_key="fake", scrape_websites=True)
    out = run_single_lookup(
        query="The Lagoon Colombo Sri Lanka",
        activity_name="The Lagoon",
        area="Colombo",
        config=cfg,
        client=client,
        profile=spices,
        strategy="serper_first",
    )
    assert out["email"] == ""
    assert out["confidence"] != "High"


def test_website_scraper_falls_back_to_root_homepage_when_subpage_lacks_contacts():
    from src.providers import WebsiteScraper

    spices = load_profile("spices_wholesale")

    def fake_get(target_url, **_kwargs):
        resp = MagicMock(spec=httpx.Response)
        resp.status_code = 200
        resp.headers = {"content-type": "text/html"}
        resp.url = target_url
        if "category/uncategorized" in target_url:
            resp.text = "<html><body><h1>Uncategorized</h1><p>No contacts here.</p></body></html>"
        elif target_url.rstrip("/") == "https://ceylonecospices.com":
            resp.text = (
                "<html><body><h1>Ceylon Eco Spices</h1>"
                "<a href='/contact-us'>Contact Us</a>"
                "<p>Email: info@ceylonecospices.com</p></body></html>"
            )
        else:
            resp.text = "<html><body><p>Call +94 11 278 4444</p></body></html>"
        return resp

    client = MagicMock(spec=httpx.Client)
    client.get.side_effect = fake_get
    data, _ = WebsiteScraper(max_subpages=2).scrape(
        "https://ceylonecospices.com/category/uncategorized/",
        client,
        profile=spices,
    )
    assert data.emails == ["info@ceylonecospices.com"]
    assert data.phones == ["+94 11 278 4444"]
