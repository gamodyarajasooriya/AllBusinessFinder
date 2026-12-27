"""Unit tests for flexible Excel/CSV mapping, dynamic profile export, and Discovery Mode."""

from io import BytesIO

import openpyxl

from src.discovery import discover_businesses
from src.excel_io import (
    EnrichedActivity,
    build_enriched_workbook,
    inspect_spreadsheet,
    load_mapped_rows,
)
from src.profiles import load_profile
from src.providers import CandidateResult, SearchConfig, SupplierOption


def test_inspect_and_load_csv_spices_with_combined_cells():
    spices = load_profile("spices_wholesale")
    csv_bytes = (
        "Company,Location,Phone,Email / Website,Contact Person,Notes,Main Products\n"
        "Samagi Spice Exports (Pvt) Ltd,Matara,+94 41-2283426 / +94 77 318 7232,samagispices@gmail.com / samagispice.com,Hasitha Wijesinghe,BRC/ISO/organic,Cinnamon\n"
        "Adam Exports (Pvt) Ltd,,,,,EDB listed,Pepper\n"
    ).encode("utf-8")

    info = inspect_spreadsheet(csv_bytes, "spices.csv", profile=spices)
    assert info["file_type"] == "csv"
    assert info["total_rows"] == 2
    assert info["suggested_mapping"]["name"] == "Company"
    assert info["suggested_mapping"]["location"] == "Location"

    rows = load_mapped_rows(csv_bytes, "spices.csv", profile=spices)
    assert len(rows) == 2
    assert rows[0].existing_email == "samagispices@gmail.com"
    assert rows[0].existing_website == "https://samagispice.com"
    assert rows[0].existing_custom_fields["contact_person"] == "Hasitha Wijesinghe"
    assert rows[0].existing_custom_fields["certifications"] == "BRC/ISO/organic"
    # Blank location works cleanly without failing!
    assert rows[1].area == ""
    assert "Sri Lanka" in rows[1].build_search_query(spices.country_name, spices.input.query_template)


def test_build_profile_workbook_for_spices_uses_custom_fields():
    spices = load_profile("spices_wholesale")
    csv_bytes = b"Company,Location\nTest Spice Co,Matale\n"
    rows = load_mapped_rows(csv_bytes, "spices.csv", profile=spices)
    enriched = [
        EnrichedActivity(
            source=rows[0],
            matched_name="Test Spice Co",
            email="sales@testspice.lk",
            phone="+94 77 555 4444",
            website="https://testspice.lk",
            provider="Direct Website Scrape",
            confidence="High",
            custom_fields={
                "contact_person": "Nimal Perera",
                "certifications": "ISO 22000, Halal",
                "main_products": "Cinnamon, Pepper",
                "moq": "500 kg",
            },
            status_label_override="Complete (Phone + Email/Site)",
            needs_call_override=False,
        )
    ]
    out_bytes = build_enriched_workbook(None, enriched, profile=spices)
    wb = openpyxl.load_workbook(BytesIO(out_bytes))
    assert "Supplier Public Data" in wb.sheetnames
    assert "Needs Research List" in wb.sheetnames
    ws = wb["Supplier Public Data"]
    headers = [ws.cell(row=1, column=c).value for c in range(1, ws.max_column + 1)]
    assert "Contact Person" in headers
    assert "Certifications / Notes" in headers
    assert "Main Products" in headers
    assert "MOQ / Bulk Info" in headers
    assert wb["Needs Research List"].max_row == 1  # No incomplete rows
    wb.close()


def test_discover_businesses_dedupes_names_and_domains(monkeypatch):
    airbnb = load_profile("airbnb_stays")

    fake_cand = CandidateResult(
        name="Ella Villa Managers",
        phone="+94 77 111 2222",
        website="https://ellavillas.lk",
        alternatives=[
            SupplierOption(name="Ella Villa Managers (Pvt) Ltd", website="https://ellavillas.lk"),
            SupplierOption(name="Hillcrest Stays", website="https://hillcreststays.lk"),
        ],
        provider="Serper.dev",
    )
    monkeypatch.setattr("src.discovery.search_serper", lambda *a, **kw: fake_cand)
    rows = discover_businesses(
        "villa management",
        ["Ella"],
        profile=airbnb,
        config=SearchConfig(serper_api_key="fake"),
        strategy="serper_first",
        max_results_per_area=5,
    )
    assert len(rows) == 2
    assert {r.activity for r in rows} == {"Ella Villa Managers", "Hillcrest Stays"}


def test_discovery_cost_optimized_escalates_to_serper_when_ddg_underfills(monkeypatch):
    airbnb = load_profile("airbnb_stays")
    ddg_cand = CandidateResult(
        name="Only One DDG Villa",
        website="https://onlyone.lk",
        provider="DuckDuckGo Free Search",
    )
    serper_cand = CandidateResult(
        name="Ella Heights Villa Management",
        phone="+94 77 123 4567",
        website="https://ellaheights.lk",
        alternatives=[
            SupplierOption(name="Nine Arch Stays", phone="+94 77 222 3333", website="https://ninearchstays.lk", source_type="Google Maps / Places"),
            SupplierOption(name="Ravana Retreats", phone="+94 71 333 4444", website="https://ravanaretreats.lk", source_type="Google Maps / Places"),
        ],
        provider="Serper.dev",
    )
    monkeypatch.setattr("src.discovery.search_duckduckgo_html", lambda *a, **kw: ddg_cand)
    monkeypatch.setattr("src.discovery.search_serper", lambda *a, **kw: serper_cand)

    rows = discover_businesses(
        "villa management",
        ["Ella"],
        profile=airbnb,
        config=SearchConfig(serper_api_key="fake"),
        strategy="cost_optimized",
        max_results_per_area=4,
    )
    assert len(rows) == 4
    assert "Ella Heights Villa Management" in {r.activity for r in rows}


def test_discovery_skips_directories_associations_and_list_pages(monkeypatch):
    from src.profiles import profile_from_dict

    blank_profile = profile_from_dict(
        {
            "profile_id": "tea_custom",
            "display_name": "Tea Custom",
            "default_strategy": "serper_first",
            "allowed_strategies": ["free_only", "cost_optimized", "serper_first", "google_places_first"],
            "search": {"trusted_directory_domains": []},
        }
    )
    fake_cand = CandidateResult(
        name="Tea Exporters Association Sri Lanka",
        website="https://teasrilanka.org/",
        alternatives=[
            SupplierOption(name="Export Pure Ceylon Tea", website="https://www.srilankabusiness.com/exporters-directory/tea/"),
            SupplierOption(name="Sri Lankan tea exporters list", website="https://www.viconyteas.com/directory/tea-exporters/"),
            SupplierOption(name="Eswaran Brothers Exports", phone="0114 796 796", website="http://www.eswaran.com/", source_type="Google Maps / Places"),
            SupplierOption(name="Dilmah Ceylon Tea", phone="+94 11 482 2000", website="https://www.dilmahtea.com/", source_type="Google Maps / Places"),
        ],
        provider="Serper.dev",
    )
    monkeypatch.setattr("src.discovery.search_serper", lambda *a, **kw: fake_cand)
    rows = discover_businesses(
        "tea exporters",
        ["Colombo"],
        profile=blank_profile,
        config=SearchConfig(serper_api_key="fake"),
        strategy="serper_first",
        max_results_per_area=5,
    )
    assert [r.activity for r in rows] == ["Eswaran Brothers Exports", "Dilmah Ceylon Tea"]


def test_discovery_filters_best_in_city_listicle_without_leading_the(monkeypatch):
    spices = load_profile("spices_wholesale")
    fake_cand = CandidateResult(
        name="Best restaurants in Kandy, Sri Lanka",
        website="https://www.radissonhotels.com/en-us/hotels/radisson-kandy/restaurants-and-bars",
        alternatives=[
            SupplierOption(name="Hideout Lounge", phone="+94 77 313 4558", website="https://hideoutlounge.lk/", source_type="Google Maps / Places"),
        ],
        provider="Serper.dev",
    )
    monkeypatch.setattr("src.discovery.search_serper", lambda *a, **kw: fake_cand)
    rows = discover_businesses(
        "restaurants",
        ["Kandy"],
        profile=spices,
        config=SearchConfig(serper_api_key="fake"),
        strategy="serper_first",
        max_results_per_area=5,
    )
    assert [r.activity for r in rows] == ["Hideout Lounge"]
