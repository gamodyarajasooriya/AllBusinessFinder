"""Endpoint tests for the FastAPI web interface."""

from io import BytesIO
import time

from fastapi.testclient import TestClient
import openpyxl

import app as web_app
from src.excel_io import EnrichedActivity


def _make_sample_xlsx() -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Activities"
    for col_idx, header in enumerate(["Area", "Activity", "Page on our website"], start=1):
        ws.cell(row=4, column=col_idx, value=header)
    ws.cell(row=5, column=1, value="Mirissa")
    ws.cell(row=5, column=2, value="Blue Whale Watching Tour")
    ws.cell(row=5, column=3, value="/sri-lanka/mirissa/activities/blue-whale-watching-tour-raja")
    ws.cell(row=6, column=1, value="Ella")
    ws.cell(row=6, column=2, value="Flying Ravana Mega Zip Line")
    ws.cell(row=6, column=3, value="/sri-lanka/ella/activities/flying-ravana-mega-zip-line")
    buf = BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()


def test_index_and_inspect_workbook():
    client = TestClient(web_app.app)
    res = client.get("/")
    assert res.status_code == 200
    assert "Multi-Business Data" in res.text

    xlsx_bytes = _make_sample_xlsx()
    inspect_res = client.post(
        "/api/inspect",
        files={"file": ("sample.xlsx", xlsx_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    assert inspect_res.status_code == 200
    payload = inspect_res.json()
    assert payload["total_activities"] == 2
    assert {a["area"] for a in payload["areas"]} == {"Mirissa", "Ella"}


def test_job_lifecycle_and_download(monkeypatch):
    def fake_enrich(rows, config, use_cache=True, progress_callback=None, **kwargs):
        results = []
        for idx, row in enumerate(rows, start=1):
            item = EnrichedActivity(
                source=row,
                matched_name="Test Operator",
                email="info@test.lk",
                phone="+94 77 000 0000",
                source_url="https://www.tripadvisor.com/Attraction_Review-test",
                maps_url="https://www.google.com/maps?cid=999",
                public_price="50",
                currency="USD",
                provider="Mock",
                confidence="High",
                alternatives=[
                    {"name": "Second Operator", "phone": "+94 71 111 2222", "website": "https://second.lk"}
                ],
            )
            results.append(item)
            if progress_callback:
                progress_callback(idx, len(rows), item)
        return results

    monkeypatch.setattr(web_app, "enrich_activities", fake_enrich)

    client = TestClient(web_app.app)
    xlsx_bytes = _make_sample_xlsx()
    start_res = client.post(
        "/api/jobs",
        files={"file": ("sample.xlsx", xlsx_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        data={"areas_json": '["Mirissa"]', "limit_rows": "0"},
    )
    assert start_res.status_code == 200
    job_id = start_res.json()["job_id"]

    job_data = {}
    for _ in range(20):
        poll = client.get(f"/api/jobs/{job_id}")
        assert poll.status_code == 200
        job_data = poll.json()
        if job_data["done"]:
            break
        time.sleep(0.05)

    assert job_data["done"] is True
    assert job_data["completed"] == 1
    assert job_data["results"][0]["area"] == "Mirissa"
    assert job_data["results"][0]["maps_url"] == "https://www.google.com/maps?cid=999"
    assert len(job_data["results"][0]["alternatives"]) == 1

    dl_res = client.get(f"/api/jobs/{job_id}/download")
    assert dl_res.status_code == 200
    wb = openpyxl.load_workbook(BytesIO(dl_res.content))
    assert "Activity Public Data" in wb.sheetnames
    assert "All Supplier Options" in wb.sheetnames
    assert "Needs Call List" in wb.sheetnames
    wb.close()


def test_profiles_estimate_usage_balances_and_history(monkeypatch, tmp_path):
    from src.storage import Storage

    test_store = Storage(db_path=tmp_path / "web_test.db")
    monkeypatch.setattr(web_app, "get_storage", lambda: test_store)
    try:
        client = TestClient(web_app.app)

        # Profiles endpoint lists all 3 starter profiles
        p_res = client.get("/api/profiles")
        assert p_res.status_code == 200
        ids = {p["profile_id"] for p in p_res.json()["profiles"]}
        assert {"bsl_tours", "airbnb_stays", "spices_wholesale"} <= ids

        # Estimate endpoint works for both enrich CSV and discover mode
        csv_bytes = b"Company,Location\nSamagi Spice,Matara\nHDDES Extracts,Colombo\n"
        est_res = client.post(
            "/api/estimate",
            files={"file": ("spices.csv", csv_bytes, "text/csv")},
            data={"profile_id": "spices_wholesale", "strategy": "free_only", "use_gemini": "off"},
        )
        assert est_res.status_code == 200
        assert est_res.json()["total_rows"] == 2
        assert est_res.json()["estimated_cost_usd"] == 0.0

        est_disc = client.post(
            "/api/estimate",
            data={
                "mode": "discover",
                "profile_id": "airbnb_stays",
                "strategy": "google_places_first",
                "discover_areas_json": '["Ella"]',
                "max_results_per_area": "5",
                "google_places_api_key": "fake",
                "use_gemini": "off",
            },
        )
        assert est_disc.status_code == 200
        assert est_disc.json()["total_rows"] == 5

        # Manual balance update + usage summary
        bal_res = client.put(
            "/api/balances/serper",
            json={"starting_balance_credits": 2500, "note": "Initial test"},
        )
        assert bal_res.status_code == 200
        assert bal_res.json()["balance"]["remaining_credits"] == 2500

        usage_res = client.get("/api/usage")
        assert usage_res.status_code == 200
        assert "today" in usage_res.json()
        assert "balances" in usage_res.json()

        # Job history endpoint
        hist_res = client.get("/api/jobs")
        assert hist_res.status_code == 200
        assert "jobs" in hist_res.json()
    finally:
        test_store.dispose()


def test_profile_crud_endpoints_create_edit_delete(monkeypatch, tmp_path):
    from src import profiles as prof_mod

    # Copy starter template into isolated tmp_path so real profiles/ stays clean
    tpl_src = prof_mod.PROFILES_DIR / "spices_wholesale.json"
    (tmp_path / "spices_wholesale.json").write_text(tpl_src.read_text(encoding="utf-8"), encoding="utf-8")
    bsl_src = prof_mod.PROFILES_DIR / "bsl_tours.json"
    (tmp_path / "bsl_tours.json").write_text(bsl_src.read_text(encoding="utf-8"), encoding="utf-8")

    monkeypatch.setattr(prof_mod, "PROFILES_DIR", tmp_path)
    monkeypatch.setattr(web_app, "list_profiles", lambda: prof_mod.list_profiles(tmp_path))
    monkeypatch.setattr(web_app, "load_profile_raw", lambda pid: prof_mod.load_profile_raw(pid, tmp_path))
    monkeypatch.setattr(
        web_app,
        "build_profile_dict_from_form",
        lambda data, base_profile_id="spices_wholesale": prof_mod.build_profile_dict_from_form(
            data, base_profile_id=base_profile_id, profiles_dir=tmp_path
        ),
    )
    monkeypatch.setattr(web_app, "save_profile", lambda raw: prof_mod.save_profile(raw, tmp_path))
    monkeypatch.setattr(web_app, "delete_profile", lambda pid: prof_mod.delete_profile(pid, tmp_path))

    client = TestClient(web_app.app)

    # Create a brand-new profile from the UI payload (Tea Exporters)
    create_res = client.post(
        "/api/profiles",
        json={
            "display_name": "Tea Exporters",
            "base_profile_id": "spices_wholesale",
            "country_name": "Sri Lanka",
            "country_code": "lk",
            "phone_country_only": True,
            "default_strategy": "cost_optimized",
            "completion_mode": "phone_and_digital",
            "custom_fields": "Contact Person, Certifications, Tea Grades",
            "trusted_directory_domains": "srilankateaboard.lk",
            "suggested_keywords": "ceylon tea exporter, bulk tea supplier",
        },
    )
    assert create_res.status_code == 200
    created = create_res.json()["profile"]
    assert created["profile_id"] == "tea_exporters"
    assert "ceylon tea exporter" in created["suggested_keywords"]
    assert any(cf["key"] == "tea_grades" for cf in created["custom_fields"])

    # Read editable detail
    get_res = client.get("/api/profiles/tea_exporters")
    assert get_res.status_code == 200
    assert get_res.json()["trusted_directory_domains"] == "srilankateaboard.lk"

    # Update profile
    upd_res = client.put(
        "/api/profiles/tea_exporters",
        json={
            "display_name": "Ceylon Tea Exporters",
            "default_strategy": "serper_first",
            "completion_mode": "contact_only",
            "allow_nightly_rates": False,
        },
    )
    assert upd_res.status_code == 200
    assert upd_res.json()["profile"]["default_strategy"] == "serper_first"

    # Default bsl_tours cannot be deleted
    assert client.delete("/api/profiles/bsl_tours").status_code == 400

    # Custom profile can be deleted cleanly
    assert client.delete("/api/profiles/tea_exporters").status_code == 200


def test_preview_csv_export_and_retry_missing(monkeypatch, tmp_path):
    from src.storage import Storage

    test_store = Storage(db_path=tmp_path / "ux_test.db")
    monkeypatch.setattr(web_app, "get_storage", lambda: test_store)
    try:
        client = TestClient(web_app.app)

        # 1. Inspect returns first 5 preview rows with auto-split fields
        csv_bytes = (
            "Company,Location,Phone,Email / Website\n"
            "Samagi Spice,Matara,+94 41 228 3426,samagi@gmail.com / samagispice.com\n"
            "Unknown Co,Colombo,,\n"
        ).encode("utf-8")
        ins = client.post(
            "/api/inspect",
            files={"file": ("s.csv", csv_bytes, "text/csv")},
            data={"profile_id": "spices_wholesale"},
        )
        assert ins.status_code == 200
        preview = ins.json()["preview_rows"]
        assert len(preview) == 2
        assert preview[0]["email"] == "samagi@gmail.com"
        assert preview[0]["website"] == "https://samagispice.com"

        # 2. Seed a completed job with 1 complete + 1 missing row
        test_store.create_job(
            job_id="job_orig",
            profile_id="spices_wholesale",
            mode="enrich",
            strategy="cost_optimized",
            filename="s.csv",
            total=2,
        )
        test_store.save_job_result(
            "job_orig",
            0,
            2,
            {
                "row_number": 2,
                "area": "Matara",
                "activity": "Samagi Spice",
                "status": "Complete (Phone + Email/Site)",
                "needs_call": False,
                "phone": "+94 41 228 3426",
                "email": "samagi@gmail.com",
                "website": "https://samagispice.com",
                "custom_fields": {"main_products": "Cinnamon"},
            },
        )
        test_store.save_job_result(
            "job_orig",
            1,
            3,
            {
                "row_number": 3,
                "area": "Colombo",
                "activity": "Unknown Co",
                "status": "Needs Research",
                "needs_call": True,
                "phone": "",
                "email": "",
                "website": "",
                "custom_fields": {},
            },
        )
        test_store.update_job("job_orig", status="completed", completed=2)

        # 3. CSV download works and contains UTF-8 BOM + headers + data
        csv_dl = client.get("/api/jobs/job_orig/download-csv")
        assert csv_dl.status_code == 200
        assert "text/csv" in csv_dl.headers["content-type"]
        text = csv_dl.content.decode("utf-8-sig")
        assert "Samagi Spice" in text
        assert "Unknown Co" in text
        assert "Cinnamon" in text

        # 4. Retry missing runs ONLY the 1 incomplete row
        called_rows = []

        def fake_enrich(rows, config, progress_callback=None, **kwargs):
            called_rows.extend([r.activity for r in rows])
            out = []
            for idx, r in enumerate(rows, start=1):
                item = EnrichedActivity(
                    source=r,
                    matched_name="Unknown Co",
                    phone="+94 11 222 3333",
                    email="info@unknown.lk",
                    website="https://unknown.lk",
                    provider="Mock",
                    confidence="High",
                )
                out.append(item)
                if progress_callback:
                    progress_callback(idx, len(rows), item)
            return out

        monkeypatch.setattr(web_app, "enrich_activities", fake_enrich)
        ret = client.post("/api/jobs/job_orig/retry-missing", json={"strategy": "free_only"})
        assert ret.status_code == 200
        assert ret.json()["total"] == 1
        retry_id = ret.json()["job_id"]
        for _ in range(25):
            st = client.get(f"/api/jobs/{retry_id}").json()
            if st["done"]:
                break
            time.sleep(0.05)
        assert called_rows == ["Unknown Co"]
        assert st["done"] is True
    finally:
        test_store.dispose()
