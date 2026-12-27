"""Unit tests for multi-supplier collection and social/Maps fallback links."""

from unittest.mock import MagicMock

import httpx

from src.providers import search_serper


def _mock_response(payload: dict, status_code: int = 200) -> MagicMock:
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = status_code
    resp.json.return_value = payload
    resp.raise_for_status.return_value = None
    return resp


def test_search_serper_collects_all_reliable_suppliers_beyond_three():
    client = MagicMock(spec=httpx.Client)
    places_payload = {
        "places": [
            {
                "title": "Selvi Cooking Class",
                "address": "60A Main Street, Arugam Bay",
                "phoneNumber": "076 379 4030",
                "website": "",
                "cid": "1001",
            },
            {
                "title": "Arugam Bay Kitchen",
                "address": "Beach Road, Arugam Bay",
                "phoneNumber": "077 222 3344",
                "website": "https://arugamkitchen.lk",
                "cid": "1002",
            },
            {
                "title": "East Coast Spice Cooking",
                "address": "Pottuvil Road",
                "phoneNumber": "071 555 6677",
                "website": "https://eastcoastspice.lk",
                "cid": "1003",
            },
        ]
    }
    search_payload = {
        "organic": [
            {
                "title": "Selvi Cooking Class - Facebook",
                "link": "https://www.facebook.com/selvicooking",
                "snippet": "Cooking class in Arugam Bay",
            },
            {
                "title": "Lagoon Coconut Cooking Class | Arugam Bay",
                "link": "https://lagooncooking.lk/rates",
                "snippet": "Coconut Farm and Cooking Class from $30 per person",
            },
            {
                "title": "Arugam Village Cooking Tours",
                "link": "https://arugamvillagecooking.com",
                "snippet": "Traditional Sri Lankan cooking class in Arugam Bay",
            },
            {
                "title": "Unrelated Software Blog",
                "link": "https://randomtechblog.example.org/python",
                "snippet": "Learn Python programming",
            },
        ]
    }
    client.post.side_effect = [_mock_response(places_payload), _mock_response(search_payload)]

    res = search_serper(
        "Coconut Farm and Cooking Class Arugam Bay Sri Lanka",
        "fake-key",
        client,
        activity_name="Coconut Farm and Cooking Class",
        area="Arugam Bay",
    )
    assert res is not None
    assert res.name == "Selvi Cooking Class"
    assert res.website == ""
    # Since primary place had no website, Facebook fallback link and Google Maps link are captured
    assert res.source_url == "https://www.facebook.com/selvicooking"
    assert res.maps_url == "https://www.google.com/maps?cid=1001"
    # More than 3 reliable options collected (2 other Places + 2 relevant official websites), unrelated blog excluded
    alt_names = [a.name for a in res.alternatives]
    assert len(res.alternatives) >= 4
    assert "Arugam Bay Kitchen" in alt_names
    assert "East Coast Spice Cooking" in alt_names
    assert "Lagoon Coconut Cooking Class" in alt_names
    assert "Arugam Village Cooking Tours" in alt_names
    assert "Unrelated Software Blog" not in alt_names


def test_search_serper_uses_facebook_or_maps_when_no_official_website():
    client = MagicMock(spec=httpx.Client)
    places_payload = {
        "places": [
            {
                "title": "Mr Fisherman",
                "address": "Arugam Bay",
                "phoneNumber": "+94 76 432 6808",
                "website": "",
                "cid": "5555",
            }
        ]
    }
    search_payload = {
        "organic": [
            {
                "title": "Mr Fisherman Arugam Bay - Tripadvisor",
                "link": "https://www.tripadvisor.com/Attraction_Review-mr-fisherman",
                "snippet": "Fresh catch dinner on the beach",
            }
        ]
    }
    client.post.side_effect = [_mock_response(places_payload), _mock_response(search_payload)]

    res = search_serper(
        "Fisherman's Fresh Catch Dinner Arugam Bay Sri Lanka",
        "fake-key",
        client,
        activity_name="Fisherman's Fresh Catch Dinner",
        area="Arugam Bay",
    )
    assert res is not None
    assert res.website == ""
    assert res.source_url == "https://www.tripadvisor.com/Attraction_Review-mr-fisherman"
    assert res.maps_url == "https://www.google.com/maps?cid=5555"


def test_search_serper_rejects_blogs_hotel_directories_and_area_only_matches():
    client = MagicMock(spec=httpx.Client)
    places_payload = {
        "places": [
            {
                "title": "Local Operator",
                "address": '"The tour was amazing and we loved it"',
                "phoneNumber": "077 111 2222",
                "website": "",
                "cid": "7777",
            }
        ]
    }
    search_payload = {
        "organic": [
            {
                "title": "Arugam Bay: Sri Lanka's Surf Capital",
                "link": "https://ceylonexplora.com/blogs/arugam-bay-surf-capital-sri-lanka-guide",
                "snippet": "Arugam Bay is in Ampara District near Pottuvil town.",
            },
            {
                "title": "Sri Lanka Small Group Tours: Ampara",
                "link": "https://begovo.com/inspiration/sri-lanka-small-group-tours-ampara/",
                "snippet": "Explore Ampara and Arugam Bay.",
            },
            {
                "title": "Aprota Villas Arugambay",
                "link": "https://atlantic.lv/hotel/colombo/aprota-villas-arugambay",
                "snippet": "Book rooms near Arugam Bay and Ampara.",
            },
            {
                "title": "Arugam Bay Taxi Service",
                "link": "https://ceylontaxi.lk/arugam-bay-taxi-cab-service/",
                "snippet": "Airport transfers in Arugam Bay and Ampara.",
            },
            {
                "title": "Ampara Tank & Heritage Safari",
                "link": "https://amparatanksafari.lk/tours",
                "snippet": "Guided Ampara tank system tour departing from Arugam Bay.",
            },
        ]
    }
    client.post.side_effect = [_mock_response(places_payload), _mock_response(search_payload)]

    res = search_serper(
        "Ampara Town and Tank System Tour Arugam Bay Sri Lanka",
        "fake-key",
        client,
        activity_name="Ampara Town and Tank System Tour",
        area="Arugam Bay",
    )
    assert res is not None
    # Review quote should not be stored as a street address
    assert res.address == ""
    alt_names = [a.name for a in res.alternatives]
    assert alt_names == ["Ampara Tank & Heritage Safari"]


def test_search_serper_filters_out_of_area_places_and_stock_domains():
    client = MagicMock(spec=httpx.Client)
    places_payload = {
        "places": [
            {
                "title": "WildWave Kayaking - Diyatha Uyana",
                "address": "Diyatha Uyana, Colombo",
                "phoneNumber": "077 111 0000",
                "website": "https://wildwave.lk",
                "cid": "111",
            },
            {
                "title": "Kayaking Kalawewa",
                "address": "Kalawewa, Anuradhapura Rd",
                "phoneNumber": "077 222 0000",
                "website": "https://kalawewa.lk",
                "cid": "222",
            },
        ]
    }
    search_payload = {
        "organic": [
            {
                "title": "Sigiriya Kayak Stock Photo",
                "link": "https://www.shutterstock.com/search/sigiriya-kayak",
                "snippet": "Sigiriya canoe hire stock photos",
            },
            {
                "title": "Sigiriya Reservoir Canoe Tours",
                "link": "https://sigiriyacanoe.lk/",
                "snippet": "Budget canoe hire in Sigiriya",
            },
        ]
    }
    client.post.side_effect = [_mock_response(places_payload), _mock_response(search_payload)]

    res = search_serper(
        "Budget Solo Canoe Hire Sigiriya Sri Lanka",
        "fake-key",
        client,
        activity_name="Budget Solo Canoe Hire",
        area="Sigiriya",
    )
    assert res is not None
    # Diyatha Uyana (Colombo) was filtered out; Kalawewa (Sigiriya cluster) became primary
    assert res.name == "Kayaking Kalawewa"
    alt_urls = [a.website for a in res.alternatives]
    assert "https://sigiriyacanoe.lk/" in alt_urls
    assert all("shutterstock.com" not in u for u in alt_urls)


def test_run_single_lookup_prefers_official_website_price_over_blog_snippet(monkeypatch):
    from src.providers import SearchConfig, run_single_lookup, CandidateResult

    fake_cand = CandidateResult(
        name="Sigiriya Lion Rock",
        website="https://sigiriyafortress.com/",
        source_url="https://sigiriyafortress.com/",
        snippet="Pidurangala Rock entry fee: 1000 LKR per person.",
        provider="Serper.dev",
    )
    monkeypatch.setattr("src.providers.search_serper", lambda *a, **kw: fake_cand)

    html = "<html><body><p>Ticket price for foreign adult: USD 35 per person. Email info@sigiriyafortress.com</p></body></html>"
    fake_resp = MagicMock(spec=httpx.Response)
    fake_resp.status_code = 200
    fake_resp.headers = {"content-type": "text/html"}
    fake_resp.text = html
    fake_resp.url = "https://sigiriyafortress.com/"

    client = MagicMock(spec=httpx.Client)
    client.get.return_value = fake_resp

    cfg = SearchConfig(serper_api_key="fake", scrape_websites=True)
    out = run_single_lookup("Early Access Climb Sigiriya", "Early Access Climb", "Sigiriya", cfg, client)
    assert out["public_price"] == "35"
    assert out["currency"] == "USD"


def test_run_single_lookup_promotes_reliable_supplier_when_primary_is_empty_landmark(monkeypatch):
    from src.providers import SearchConfig, run_single_lookup, CandidateResult, SupplierOption

    fake_cand = CandidateResult(
        name="Abhayagiriya Stupa",
        website="",
        source_url="https://www.tripadvisor.com/Attraction_Review-Abhayagiriya",
        snippet="",
        provider="Serper.dev",
        alternatives=[
            SupplierOption(
                name="Anuradhapura Bike Tours",
                phone="+94 77 555 4433",
                email="info@anuradhapurabikes.lk",
                website="https://anuradhapurabikes.lk",
                source_url="https://anuradhapurabikes.lk",
                public_price="28",
                currency="USD",
                source_type="Official Website",
            )
        ],
    )
    monkeypatch.setattr("src.providers.search_serper", lambda *a, **kw: fake_cand)

    client = MagicMock(spec=httpx.Client)
    cfg = SearchConfig(serper_api_key="fake", scrape_websites=False)
    out = run_single_lookup("Abhayagiri Ride Anuradhapura", "Abhayagiri Ride", "Anuradhapura", cfg, client)
    assert out["matched_name"] == "Anuradhapura Bike Tours"
    assert out["phone"] == "+94 77 555 4433"
    assert out["email"] == "info@anuradhapurabikes.lk"
    assert out["public_price"] == "28"
    # Promoted alternative operator does not match 'Abhayagiri' in name/domain -> capped at Medium
    assert out["confidence"] == "Medium"
