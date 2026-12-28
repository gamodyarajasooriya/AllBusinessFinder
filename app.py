"""FastAPI web application for the Multi-Business Data & Lead Finder."""

from __future__ import annotations

import argparse
from collections import Counter
import csv
from datetime import datetime, timezone
from io import StringIO
import json
import os
from pathlib import Path
import threading
from typing import Any
import uuid
import webbrowser

from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel
import uvicorn

from src.discovery import discover_businesses
from src.excel_io import (
    ActivityRow,
    EnrichedActivity,
    build_enriched_workbook,
    inspect_spreadsheet,
    load_activities,
    load_mapped_rows,
)
from src.guardrails import BudgetController, JobLimits, estimate_job_cost
from src.pipeline import analyze_rows_for_estimate, enrich_activities
from src.profiles import (
    BusinessProfile,
    build_profile_dict_from_form,
    delete_profile,
    get_default_profile,
    list_profiles,
    load_pricing_config,
    load_profile,
    load_profile_raw,
    save_profile,
)
from src.providers import SearchConfig
from src.storage import get_storage


load_dotenv()

BASE_DIR = Path(__file__).resolve().parent
INDEX_HTML = BASE_DIR / "static" / "index.html"

app = FastAPI(title="Multi-Business Data & Lead Finder")

# Live in-process BudgetControllers for active jobs (jobs themselves persist in SQLite/Postgres)
ACTIVE_CONTROLLERS: dict[str, BudgetController] = {}
CONTROLLERS_LOCK = threading.Lock()


class BalanceUpdateRequest(BaseModel):
    starting_balance_credits: int | None = None
    starting_balance_usd: float | None = None
    note: str = ""


class RetryMissingRequest(BaseModel):
    strategy: str = ""
    use_gemini: str = "if_missing"
    max_budget_usd: float | None = None
    use_cache: bool = False


class ProfileUpsertRequest(BaseModel):
    display_name: str
    profile_id: str = ""
    base_profile_id: str = "spices_wholesale"
    description: str = ""
    country_name: str = "Sri Lanka"
    country_code: str = "lk"
    phone_country_only: bool = True
    default_strategy: str = "cost_optimized"
    use_gemini: str = "if_missing"
    allow_fallback_on_limit: bool = True
    fill_missing_only: bool = True
    extract_prices: bool = True
    allow_nightly_rates: bool | None = None
    completion_mode: str = "phone_and_digital"
    custom_fields: str = ""
    trusted_directory_domains: str = ""
    excluded_domains: str = ""
    suggested_keywords: str = ""


def _resolve_profile(profile_id: str) -> BusinessProfile:
    clean_id = (profile_id or "").strip()
    if not clean_id:
        return get_default_profile()
    try:
        return load_profile(clean_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _serialize_result(item: EnrichedActivity) -> dict[str, object]:
    return {
        "row_number": item.source.row_number,
        "area": item.source.area,
        "activity": item.source.activity,
        "status": item.status,
        "needs_call": item.needs_call,
        "matched_name": item.matched_name,
        "email": item.email,
        "phone": item.phone,
        "address": item.address,
        "website": item.website,
        "source_url": item.source_url,
        "maps_url": item.maps_url,
        "public_price": item.public_price,
        "currency": item.currency,
        "price_notes": item.price_notes,
        "price_source": item.price_source,
        "provider": item.provider,
        "source_provider": item.source_provider,
        "source_type": item.source_type,
        "confidence": item.confidence,
        "alternatives": item.alternatives,
        "custom_fields": item.custom_fields,
    }


def _reconstruct_enriched(serialized: dict[str, Any]) -> EnrichedActivity:
    row = ActivityRow(
        row_number=int(serialized.get("row_number") or 0),
        area=str(serialized.get("area") or ""),
        activity=str(serialized.get("activity") or ""),
        duration="",
        group_size="",
        included="",
        page_path="",
    )
    return EnrichedActivity(
        source=row,
        matched_name=str(serialized.get("matched_name") or ""),
        email=str(serialized.get("email") or ""),
        phone=str(serialized.get("phone") or ""),
        address=str(serialized.get("address") or ""),
        website=str(serialized.get("website") or ""),
        source_url=str(serialized.get("source_url") or ""),
        maps_url=str(serialized.get("maps_url") or ""),
        public_price=str(serialized.get("public_price") or ""),
        currency=str(serialized.get("currency") or ""),
        price_notes=str(serialized.get("price_notes") or ""),
        price_source=str(serialized.get("price_source") or ""),
        provider=str(serialized.get("provider") or ""),
        source_provider=str(serialized.get("source_provider") or ""),
        source_type=str(serialized.get("source_type") or ""),
        confidence=str(serialized.get("confidence") or "Low"),
        alternatives=list(serialized.get("alternatives") or []),
        custom_fields=dict(serialized.get("custom_fields") or {}),
        status_label_override=str(serialized.get("status") or ""),
        needs_call_override=bool(serialized.get("needs_call")) if "needs_call" in serialized else None,
    )


def _load_rows_for_job(
    content: bytes,
    filename: str,
    profile: BusinessProfile,
    sheet_name: str,
    column_mapping_json: str,
) -> list[ActivityRow]:
    mapping: dict[str, str] | None = None
    if column_mapping_json and column_mapping_json.strip() not in ("", "{}"):
        try:
            parsed = json.loads(column_mapping_json)
            if isinstance(parsed, dict):
                mapping = {str(k): str(v) for k, v in parsed.items() if v}
        except json.JSONDecodeError:
            mapping = None

    is_csv = filename.lower().endswith(".csv")
    if profile.export.use_legacy_bsl_layout and not is_csv and not sheet_name and not mapping:
        try:
            return load_activities(content)
        except Exception:
            return load_mapped_rows(content, filename=filename, profile=profile)
    return load_mapped_rows(
        content,
        filename=filename,
        sheet_name=sheet_name,
        column_mapping=mapping,
        profile=profile,
    )


def _parse_str_list(raw_json: str) -> list[str]:
    try:
        data = json.loads(raw_json or "[]")
        if isinstance(data, list):
            return [str(x).strip() for x in data if str(x).strip()]
    except json.JSONDecodeError:
        pass
    return []


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    """Serve the browser UI."""
    if not INDEX_HTML.exists():
        raise HTTPException(status_code=500, detail="UI template static/index.html not found.")
    return HTMLResponse(
        INDEX_HTML.read_text(encoding="utf-8"),
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.get("/api/config-status")
def config_status() -> dict[str, Any]:
    """Return whether optional API keys are configured in .env (booleans only) plus pricing table."""
    cfg = SearchConfig.from_env()
    return {
        "google_places": bool(cfg.google_places_api_key),
        "serper": bool(cfg.serper_api_key),
        "gemini": bool(cfg.gemini_api_key),
        "pricing": load_pricing_config(),
    }


@app.get("/api/profiles")
def get_profiles() -> dict[str, Any]:
    """Return all available business profiles for the selector dropdown."""
    items = [p.to_summary_dict() for p in list_profiles()]
    return {"profiles": items, "default_profile_id": "bsl_tours"}


@app.get("/api/profiles/{profile_id}")
def get_profile_detail(profile_id: str) -> dict[str, Any]:
    """Return editable fields for a single business profile."""
    try:
        raw = load_profile_raw(profile_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    ext = raw.get("extraction") or {}
    srch = raw.get("search") or {}
    comp = raw.get("completion") or {}
    noise = [str(x).lower() for x in (ext.get("price_exclude_noise") or [])]
    return {
        "profile_id": raw.get("profile_id", profile_id),
        "display_name": raw.get("display_name", profile_id),
        "description": raw.get("description", ""),
        "country_name": raw.get("country_name", "Sri Lanka"),
        "country_code": raw.get("country_code", "lk"),
        "phone_country_only": bool(raw.get("phone_country_only", False)),
        "default_strategy": raw.get("default_strategy", "cost_optimized"),
        "use_gemini": raw.get("use_gemini", "if_missing"),
        "allow_fallback_on_limit": bool(raw.get("allow_fallback_on_limit", True)),
        "fill_missing_only": bool(raw.get("fill_missing_only", True)),
        "extract_prices": bool(ext.get("extract_prices", True)),
        "allow_nightly_rates": "per night" not in noise,
        "completion_mode": comp.get("mode", "phone_and_digital"),
        "custom_fields": ", ".join(cf.get("label", cf.get("key", "")) for cf in (ext.get("custom_fields") or [])),
        "trusted_directory_domains": ", ".join(srch.get("trusted_directory_domains") or []),
        "excluded_domains": ", ".join(srch.get("excluded_domains") or []),
        "suggested_keywords": ", ".join(raw.get("suggested_keywords") or []),
        "is_default_protected": raw.get("profile_id") == "bsl_tours",
    }


@app.post("/api/profiles")
def create_profile(body: ProfileUpsertRequest) -> dict[str, Any]:
    """Create a new custom business profile directly from the UI (no JSON editing)."""
    try:
        raw = build_profile_dict_from_form(body.model_dump(), base_profile_id=body.base_profile_id)
        saved = save_profile(raw)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"profile": saved.to_summary_dict()}


@app.put("/api/profiles/{profile_id}")
def update_profile(profile_id: str, body: ProfileUpsertRequest) -> dict[str, Any]:
    """Update an existing business profile from the UI."""
    try:
        # Preserve existing rules as base when editing
        payload = body.model_dump()
        payload["profile_id"] = profile_id
        raw = build_profile_dict_from_form(payload, base_profile_id=profile_id)
        saved = save_profile(raw)
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"profile": saved.to_summary_dict()}


@app.delete("/api/profiles/{profile_id}")
def remove_profile(profile_id: str) -> dict[str, Any]:
    """Delete a custom business profile (default bsl_tours is protected)."""
    try:
        delete_profile(profile_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"deleted": profile_id}


@app.post("/api/inspect")
async def inspect_workbook(
    file: UploadFile = File(...),
    profile_id: str = Form("bsl_tours"),
    sheet_name: str = Form(""),
) -> dict[str, object]:
    """Inspect an uploaded .xlsx/.csv file, returning sheets, headers, suggested mapping, and area counts."""
    content = await file.read()
    filename = file.filename or "workbook.xlsx"
    profile = _resolve_profile(profile_id)
    try:
        meta = inspect_spreadsheet(content, filename=filename, profile=profile)
        chosen_sheet = sheet_name or str(meta.get("selected_sheet") or "")
        rows = _load_rows_for_job(content, filename, profile, chosen_sheet, "")
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid spreadsheet: {exc}") from exc

    area_counts = Counter((r.area or "(Blank Location)") for r in rows)
    areas = [{"area": name, "count": area_counts[name]} for name in sorted(area_counts.keys())]
    preview_rows = [
        {
            "row_number": r.row_number,
            "name": r.activity,
            "area": r.area,
            "phone": r.existing_phone,
            "email": r.existing_email,
            "website": r.existing_website,
        }
        for r in rows[:5]
    ]
    return {
        "filename": filename,
        "file_type": meta["file_type"],
        "sheets": meta["sheets"],
        "selected_sheet": chosen_sheet,
        "headers": meta["headers"],
        "suggested_mapping": meta["suggested_mapping"],
        "total_activities": len(rows),
        "areas": areas,
        "preview_rows": preview_rows,
    }


@app.post("/api/estimate")
async def estimate_job(
    mode: str = Form("enrich"),
    profile_id: str = Form("bsl_tours"),
    strategy: str = Form(""),
    use_gemini: str = Form(""),
    file: UploadFile | None = File(None),
    sheet_name: str = Form(""),
    column_mapping_json: str = Form("{}"),
    areas_json: str = Form("[]"),
    limit_rows: int = Form(0),
    discover_areas_json: str = Form("[]"),
    max_results_per_area: int = Form(10),
    google_places_api_key: str = Form(""),
    serper_api_key: str = Form(""),
    gemini_api_key: str = Form(""),
    use_cache: bool = Form(True),
    fill_missing_only: bool = Form(True),
    dedupe_rows: bool = Form(True),
) -> dict[str, Any]:
    """Return a live pre-run API call & USD cost estimate before starting a job."""
    profile = _resolve_profile(profile_id)
    active_strategy = strategy or profile.default_strategy
    active_gemini = use_gemini or profile.use_gemini
    env_cfg = SearchConfig.from_env()
    config = SearchConfig(
        google_places_api_key=google_places_api_key.strip() or env_cfg.google_places_api_key,
        serper_api_key=serper_api_key.strip() or env_cfg.serper_api_key,
        gemini_api_key=gemini_api_key.strip() or env_cfg.gemini_api_key,
    )
    storage = get_storage()

    if mode == "discover":
        areas = _parse_str_list(discover_areas_json) or [profile.country_name]
        total_rows = len(areas) * max(1, min(max_results_per_area, 50))
        return estimate_job_cost(
            total_rows=total_rows,
            strategy=active_strategy,
            use_gemini=active_gemini,
            has_google_key=bool(config.google_places_api_key),
            has_serper_key=bool(config.serper_api_key),
            has_gemini_key=bool(config.gemini_api_key),
            max_alt_scrapes=profile.max_alt_scrapes,
        )

    if file is None:
        raise HTTPException(status_code=400, detail="Upload a spreadsheet file to estimate enrichment cost.")

    content = await file.read()
    filename = file.filename or "workbook.xlsx"
    try:
        all_rows = _load_rows_for_job(content, filename, profile, sheet_name, column_mapping_json)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid spreadsheet: {exc}") from exc

    selected_areas = _parse_str_list(areas_json)
    target_rows = [
        r for r in all_rows
        if not selected_areas or (r.area or "(Blank Location)") in selected_areas or r.area in selected_areas
    ]
    if limit_rows > 0:
        target_rows = target_rows[:limit_rows]

    counts = analyze_rows_for_estimate(
        target_rows,
        profile=profile,
        config=config,
        strategy=active_strategy,
        storage=storage,
        use_cache=use_cache,
        fill_missing_only=fill_missing_only,
        dedupe_rows=dedupe_rows,
    )
    return estimate_job_cost(
        total_rows=len(target_rows),
        strategy=active_strategy,
        use_gemini=active_gemini,
        has_google_key=bool(config.google_places_api_key),
        has_serper_key=bool(config.serper_api_key),
        has_gemini_key=bool(config.gemini_api_key),
        cached_rows=counts["cached_rows"],
        skipped_complete_rows=counts["skipped_complete_rows"],
        duplicate_rows=counts["duplicate_rows"],
        direct_scrape_rows=counts["direct_scrape_rows"],
        max_alt_scrapes=profile.max_alt_scrapes,
    )


@app.post("/api/jobs")
async def start_job(
    file: UploadFile | None = File(None),
    mode: str = Form("enrich"),
    profile_id: str = Form("bsl_tours"),
    strategy: str = Form(""),
    use_gemini: str = Form(""),
    allow_fallback_on_limit: bool | None = Form(None),
    sheet_name: str = Form(""),
    column_mapping_json: str = Form("{}"),
    areas_json: str = Form("[]"),
    limit_rows: int = Form(0),
    discover_keyword: str = Form(""),
    discover_areas_json: str = Form("[]"),
    max_results_per_area: int = Form(10),
    max_budget_usd: str = Form(""),
    max_gemini_calls: str = Form(""),
    fill_missing_only: bool = Form(True),
    dedupe_rows: bool = Form(True),
    google_places_api_key: str = Form(""),
    serper_api_key: str = Form(""),
    gemini_api_key: str = Form(""),
    scrape_websites: bool = Form(True),
    use_cache: bool = Form(True),
    tenant_id: str = Form("default"),
) -> dict[str, object]:
    """Start a persistent background lookup job (Enrichment or Discovery mode)."""
    profile = _resolve_profile(profile_id)
    active_strategy = strategy or profile.default_strategy
    if active_strategy not in profile.allowed_strategies:
        raise HTTPException(
            status_code=400,
            detail=f"Strategy '{active_strategy}' is not allowed for profile '{profile.profile_id}'.",
        )
    active_gemini = use_gemini or profile.use_gemini
    allow_fallback = (
        allow_fallback_on_limit if allow_fallback_on_limit is not None else profile.allow_fallback_on_limit
    )

    budget_cap: float | None = None
    if max_budget_usd.strip():
        try:
            budget_cap = max(0.0, float(max_budget_usd.strip()))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="max_budget_usd must be a number.") from exc

    gemini_cap: int | None = None
    if max_gemini_calls.strip():
        try:
            gemini_cap = max(0, int(max_gemini_calls.strip()))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="max_gemini_calls must be an integer.") from exc

    env_cfg = SearchConfig.from_env()
    config = SearchConfig(
        google_places_api_key=google_places_api_key.strip() or env_cfg.google_places_api_key,
        serper_api_key=serper_api_key.strip() or env_cfg.serper_api_key,
        gemini_api_key=gemini_api_key.strip() or env_cfg.gemini_api_key,
        scrape_websites=scrape_websites,
    )

    storage = get_storage()
    content: bytes | None = None
    filename = ""
    target_rows: list[ActivityRow] = []

    if mode == "discover":
        if not discover_keyword.strip():
            raise HTTPException(status_code=400, detail="Please enter a business category/keyword for discovery.")
        discover_areas = _parse_str_list(discover_areas_json) or [profile.country_name]
        filename = f"discovered_{profile.profile_id}.xlsx"
        initial_total = len(discover_areas) * max(1, min(max_results_per_area, 50))
    else:
        if file is None:
            raise HTTPException(status_code=400, detail="Please upload an Excel or CSV file.")
        content = await file.read()
        filename = file.filename or "workbook.xlsx"
        try:
            all_rows = _load_rows_for_job(content, filename, profile, sheet_name, column_mapping_json)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid spreadsheet: {exc}") from exc

        selected_areas = _parse_str_list(areas_json)
        target_rows = [
            r for r in all_rows
            if not selected_areas or (r.area or "(Blank Location)") in selected_areas or r.area in selected_areas
        ]
        if limit_rows > 0:
            target_rows = target_rows[:limit_rows]
        if not target_rows:
            raise HTTPException(status_code=400, detail="No rows matched the selected area filter.")
        initial_total = len(target_rows)
        discover_areas = []

    job_id = uuid.uuid4().hex[:12]
    storage.create_job(
        job_id=job_id,
        tenant_id=tenant_id,
        profile_id=profile.profile_id,
        mode=mode,
        strategy=active_strategy,
        filename=filename,
        source_bytes=content,
        total=initial_total,
        max_budget_usd=budget_cap,
        meta={"use_gemini": active_gemini, "allow_fallback_on_limit": allow_fallback},
    )

    controller = BudgetController(
        tenant_id=tenant_id,
        job_id=job_id,
        limits=JobLimits(max_budget_usd=budget_cap, max_gemini_calls=gemini_cap, max_rows=limit_rows),
        storage=storage,
        allow_fallback_on_limit=allow_fallback,
    )
    with CONTROLLERS_LOCK:
        ACTIVE_CONTROLLERS[job_id] = controller

    def _run() -> None:
        try:
            rows_to_run = target_rows
            if mode == "discover":
                controller.set_active_provider(f"Discovering '{discover_keyword.strip()}'")
                rows_to_run = discover_businesses(
                    discover_keyword.strip(),
                    discover_areas,
                    profile=profile,
                    config=config,
                    strategy=active_strategy,
                    max_results_per_area=max_results_per_area,
                    budget_controller=controller,
                )
                storage.update_job(job_id, total=len(rows_to_run))
                if not rows_to_run:
                    storage.update_job(
                        job_id,
                        status="completed",
                        completed=0,
                        finished_at=datetime.now(timezone.utc),
                    )
                    return

            saved_count = 0

            def _on_progress(done: int, total: int, item: EnrichedActivity) -> None:
                nonlocal saved_count
                serialized = _serialize_result(item)
                storage.save_job_result(job_id, saved_count, item.source.row_number, serialized)
                saved_count += 1
                snap = controller.snapshot()
                storage.update_job(
                    job_id,
                    completed=done,
                    last_activity=f"{item.source.area or profile.country_name} - {item.source.activity}",
                    active_provider=snap["active_provider"],
                    actual_cost_usd=snap["total_cost_usd"],
                )

            final_results = enrich_activities(
                rows=rows_to_run,
                config=config,
                use_cache=use_cache,
                progress_callback=_on_progress,
                should_stop=lambda: storage.is_stop_requested(job_id),
                profile=profile,
                storage=storage,
                strategy=active_strategy,
                use_gemini=active_gemini,
                allow_fallback_on_limit=allow_fallback,
                tenant_id=tenant_id,
                job_id=job_id,
                budget_controller=controller,
                fill_missing_only=fill_missing_only,
                dedupe_rows=dedupe_rows,
            )

            # Persist exact final order
            for i, item in enumerate(final_results):
                storage.save_job_result(job_id, i, item.source.row_number, _serialize_result(item))

            snap = controller.snapshot()
            was_stopped = storage.is_stop_requested(job_id) or bool(snap["stop_reason"])
            final_reason = snap["stop_reason"] or (storage.get_job(job_id).stop_reason if was_stopped else "")
            storage.update_job(
                job_id,
                status="stopped" if was_stopped else "completed",
                stop_reason=final_reason,
                completed=len(final_results),
                actual_cost_usd=snap["total_cost_usd"],
                active_provider=snap["active_provider"],
                finished_at=datetime.now(timezone.utc),
            )
        except Exception as exc:
            storage.update_job(
                job_id,
                status="error",
                error=str(exc),
                finished_at=datetime.now(timezone.utc),
            )
        finally:
            with CONTROLLERS_LOCK:
                ACTIVE_CONTROLLERS.pop(job_id, None)

    threading.Thread(target=_run, daemon=True).start()
    return {
        "job_id": job_id,
        "total": initial_total,
        "profile_id": profile.profile_id,
        "strategy": active_strategy,
        "mode": mode,
    }


@app.get("/api/jobs")
def list_jobs(tenant_id: str = "default", limit: int = 30) -> dict[str, Any]:
    """Return persistent job history for the workspace."""
    storage = get_storage()
    jobs = storage.list_jobs(tenant_id=tenant_id, limit=min(limit, 100))
    return {
        "jobs": [
            {
                "job_id": j.job_id,
                "profile_id": j.profile_id,
                "mode": j.mode,
                "strategy": j.strategy,
                "filename": j.filename,
                "status": j.status,
                "total": j.total,
                "completed": j.completed,
                "actual_cost_usd": round(float(j.actual_cost_usd or 0.0), 6),
                "stop_reason": j.stop_reason,
                "created_at": j.created_at.isoformat() if j.created_at else "",
                "finished_at": j.finished_at.isoformat() if j.finished_at else "",
            }
            for j in jobs
        ]
    }


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str) -> dict[str, object]:
    """Return live progress, guardrail telemetry, and results for a job."""
    storage = get_storage()
    job = storage.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found.")
    with CONTROLLERS_LOCK:
        ctrl = ACTIVE_CONTROLLERS.get(job_id)
    if ctrl is not None:
        guardrails = ctrl.snapshot()
    else:
        usage = storage.get_usage_summary(job.tenant_id, job_id=job_id)
        guardrails = {
            "active_provider": job.active_provider,
            "total_cost_usd": usage["total_cost_usd"],
            "total_credits": usage["total_credits"],
            "total_calls": usage["total_calls"],
            "total_cache_hits": usage["total_cache_hits"],
            "max_budget_usd": job.max_budget_usd,
            "stop_reason": job.stop_reason,
            "disabled_providers": {},
            "budget_warning": False,
        }

    done = job.status in ("completed", "stopped", "error")
    results = storage.get_job_results(job_id)
    return {
        "job_id": job.job_id,
        "profile_id": job.profile_id,
        "mode": job.mode,
        "strategy": job.strategy,
        "status": job.status,
        "total": job.total,
        "completed": job.completed,
        "done": done,
        "last_activity": job.last_activity,
        "error": job.error,
        "stop_reason": job.stop_reason,
        "guardrails": guardrails,
        "results": results,
    }


@app.post("/api/jobs/{job_id}/stop")
def stop_job(job_id: str) -> dict[str, Any]:
    """Request graceful cancellation of a running job while keeping partial results."""
    storage = get_storage()
    ok = storage.request_stop(job_id, reason="Stopped by user")
    if not ok:
        raise HTTPException(status_code=404, detail="Job not found.")
    return {"job_id": job_id, "stop_requested": True}


@app.get("/api/jobs/{job_id}/download")
def download_job_excel(job_id: str) -> Response:
    """Export completed or stopped (partial) job results as an enriched Excel workbook."""
    storage = get_storage()
    job = storage.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found.")
    if job.status not in ("completed", "stopped", "error"):
        raise HTTPException(status_code=409, detail="Job is still running.")

    profile = _resolve_profile(job.profile_id)
    raw_results = storage.get_job_results(job_id)
    enriched_items = [_reconstruct_enriched(r) for r in raw_results]
    out_bytes = build_enriched_workbook(
        job.source_bytes,
        enriched_items,
        profile=profile,
        source_filename=job.filename,
    )
    prefix = "partial_" if job.status == "stopped" else "enriched_"
    out_name = f"{prefix}{Path(job.filename or 'results').stem}.xlsx"

    return Response(
        content=out_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{out_name}"'},
    )


@app.get("/api/jobs/{job_id}/download-csv")
def download_job_csv(job_id: str) -> Response:
    """Export completed or stopped job results as a UTF-8 CSV file (Excel/Google Sheets friendly)."""
    storage = get_storage()
    job = storage.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found.")
    if job.status not in ("completed", "stopped", "error"):
        raise HTTPException(status_code=409, detail="Job is still running.")

    profile = _resolve_profile(job.profile_id)
    raw_results = storage.get_job_results(job_id)
    custom_defs = list(profile.extraction.custom_fields)

    buf = StringIO()
    writer = csv.writer(buf)
    headers = [
        "Row",
        "Location",
        "Business / Query",
        "Status",
        "Matched Name",
        "Email",
        "Phone / WhatsApp",
        "Website",
        "Source URL",
        "Link Type",
        "Google Maps",
        "Address",
        "Public Cost",
        "Currency",
        "Price Source",
        "Price Notes",
        "Provider",
        "Confidence",
    ] + [cf.label for cf in custom_defs]
    writer.writerow(headers)

    for r in raw_results:
        cf = r.get("custom_fields") or {}
        row = [
            r.get("row_number", ""),
            r.get("area", ""),
            r.get("activity", ""),
            r.get("status", ""),
            r.get("matched_name", ""),
            r.get("email", ""),
            r.get("phone", ""),
            r.get("website", ""),
            r.get("source_url", ""),
            r.get("source_type", ""),
            r.get("maps_url", ""),
            r.get("address", ""),
            r.get("public_price", ""),
            r.get("currency", ""),
            r.get("price_source", ""),
            r.get("price_notes", ""),
            r.get("provider", ""),
            r.get("confidence", ""),
        ] + [cf.get(c.key, "") for c in custom_defs]
        writer.writerow(row)

    prefix = "partial_" if job.status == "stopped" else "enriched_"
    out_name = f"{prefix}{Path(job.filename or 'results').stem}.csv"
    csv_bytes = ("\ufeff" + buf.getvalue()).encode("utf-8")
    return Response(
        content=csv_bytes,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{out_name}"'},
    )


@app.post("/api/jobs/{job_id}/retry-missing")
def retry_missing_rows(job_id: str, body: RetryMissingRequest) -> dict[str, Any]:
    """Create a new job that retries ONLY incomplete/needs-action rows from a previous job."""
    storage = get_storage()
    orig_job = storage.get_job(job_id)
    if orig_job is None:
        raise HTTPException(status_code=404, detail="Job not found.")
    if orig_job.status not in ("completed", "stopped", "error"):
        raise HTTPException(status_code=409, detail="Job is still running.")

    raw_results = storage.get_job_results(job_id)
    missing_raw = [r for r in raw_results if r.get("needs_call")]
    if not missing_raw:
        raise HTTPException(status_code=400, detail="No incomplete rows to retry in this job.")

    profile = _resolve_profile(orig_job.profile_id)
    env_cfg = SearchConfig.from_env()
    default_retry_strategy = (
        "google_places_first"
        if env_cfg.google_places_api_key and "google_places_first" in profile.allowed_strategies
        else ("serper_first" if env_cfg.serper_api_key and "serper_first" in profile.allowed_strategies else profile.default_strategy)
    )
    active_strategy = body.strategy.strip() or default_retry_strategy
    if active_strategy not in profile.allowed_strategies:
        raise HTTPException(status_code=400, detail=f"Strategy '{active_strategy}' is not allowed.")

    retry_rows: list[ActivityRow] = [
        ActivityRow(
            row_number=int(r.get("row_number") or idx),
            area=str(r.get("area") or ""),
            activity=str(r.get("activity") or ""),
            duration="",
            group_size="",
            included="",
            page_path="",
            existing_phone=str(r.get("phone") or ""),
            existing_email=str(r.get("email") or ""),
            existing_website=str(r.get("website") or ""),
            existing_custom_fields=dict(r.get("custom_fields") or {}),
        )
        for idx, r in enumerate(missing_raw, start=1)
    ]

    new_job_id = uuid.uuid4().hex[:12]
    filename = f"retry_{Path(orig_job.filename or 'results').stem}.xlsx"
    storage.create_job(
        job_id=new_job_id,
        tenant_id=orig_job.tenant_id,
        profile_id=profile.profile_id,
        mode="enrich",
        strategy=active_strategy,
        filename=filename,
        source_bytes=None,
        total=len(retry_rows),
        max_budget_usd=body.max_budget_usd,
        meta={"retry_of": job_id, "use_gemini": body.use_gemini},
    )

    controller = BudgetController(
        tenant_id=orig_job.tenant_id,
        job_id=new_job_id,
        limits=JobLimits(max_budget_usd=body.max_budget_usd, max_rows=len(retry_rows)),
        storage=storage,
        allow_fallback_on_limit=profile.allow_fallback_on_limit,
    )
    with CONTROLLERS_LOCK:
        ACTIVE_CONTROLLERS[new_job_id] = controller

    def _run_retry() -> None:
        try:
            saved_count = 0

            def _on_progress(done: int, total: int, item: EnrichedActivity) -> None:
                nonlocal saved_count
                storage.save_job_result(new_job_id, saved_count, item.source.row_number, _serialize_result(item))
                saved_count += 1
                snap = controller.snapshot()
                storage.update_job(
                    new_job_id,
                    completed=done,
                    last_activity=f"{item.source.area or profile.country_name} - {item.source.activity}",
                    active_provider=snap["active_provider"],
                    actual_cost_usd=snap["total_cost_usd"],
                )

            final_results = enrich_activities(
                rows=retry_rows,
                config=env_cfg,
                use_cache=body.use_cache,
                progress_callback=_on_progress,
                should_stop=lambda: storage.is_stop_requested(new_job_id),
                profile=profile,
                storage=storage,
                strategy=active_strategy,
                use_gemini=body.use_gemini or profile.use_gemini,
                allow_fallback_on_limit=profile.allow_fallback_on_limit,
                tenant_id=orig_job.tenant_id,
                job_id=new_job_id,
                budget_controller=controller,
                fill_missing_only=True,
                dedupe_rows=True,
            )

            for i, item in enumerate(final_results):
                storage.save_job_result(new_job_id, i, item.source.row_number, _serialize_result(item))

            snap = controller.snapshot()
            was_stopped = storage.is_stop_requested(new_job_id) or bool(snap["stop_reason"])
            final_reason = snap["stop_reason"] or (storage.get_job(new_job_id).stop_reason if was_stopped else "")
            storage.update_job(
                new_job_id,
                status="stopped" if was_stopped else "completed",
                stop_reason=final_reason,
                completed=len(final_results),
                actual_cost_usd=snap["total_cost_usd"],
                active_provider=snap["active_provider"],
                finished_at=datetime.now(timezone.utc),
            )
        except Exception as exc:
            storage.update_job(
                new_job_id,
                status="error",
                error=str(exc),
                finished_at=datetime.now(timezone.utc),
            )
        finally:
            with CONTROLLERS_LOCK:
                ACTIVE_CONTROLLERS.pop(new_job_id, None)

    threading.Thread(target=_run_retry, daemon=True).start()
    return {
        "job_id": new_job_id,
        "retry_of": job_id,
        "total": len(retry_rows),
        "strategy": active_strategy,
    }


@app.get("/api/usage")
def get_usage(tenant_id: str = "default") -> dict[str, Any]:
    """Return workspace usage summary (today, this month, all-time) and manual balances."""
    storage = get_storage()
    now = datetime.now(timezone.utc)
    start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start_of_month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    tenant = storage.get_tenant(tenant_id)
    return {
        "tenant_id": tenant_id,
        "monthly_budget_usd": tenant.monthly_budget_usd if tenant else None,
        "monthly_credit_cap": tenant.monthly_credit_cap if tenant else None,
        "today": storage.get_usage_summary(tenant_id, since=start_of_day),
        "month": storage.get_usage_summary(tenant_id, since=start_of_month),
        "all_time": storage.get_usage_summary(tenant_id),
        "balances": storage.get_provider_balances(),
    }


@app.get("/api/balances")
def get_balances() -> dict[str, Any]:
    return {"balances": get_storage().get_provider_balances()}


@app.put("/api/balances/{provider}")
def update_balance(provider: str, body: BalanceUpdateRequest) -> dict[str, Any]:
    clean = provider.strip().lower()
    if clean not in ("serper", "google_places", "gemini"):
        raise HTTPException(status_code=400, detail="Provider must be serper, google_places, or gemini.")
    updated = get_storage().set_provider_balance(
        clean,
        starting_balance_credits=body.starting_balance_credits,
        starting_balance_usd=body.starting_balance_usd,
        note=body.note,
    )
    return {"balance": updated}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run Multi-Business Data & Lead Finder web app.")
    parser.add_argument("--host", default=os.getenv("APP_HOST", "127.0.0.1"))
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.getenv("APP_PORT") or os.getenv("PORT") or 8001),
    )
    args = parser.parse_args()
    url = f"http://{args.host}:{args.port}"
    print(f"Starting Multi-Business Data & Lead Finder at {url}")
    threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    uvicorn.run(app, host=args.host, port=args.port)
