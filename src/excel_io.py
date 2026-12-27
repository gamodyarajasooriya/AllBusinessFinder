"""Excel workbook parsing and enriched report generation for BSL Tours."""

from __future__ import annotations

from collections import defaultdict
import csv
from dataclasses import dataclass, field
from io import BytesIO, StringIO
from pathlib import Path
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import quote_plus, urlparse

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from .extractors import split_multi_value_cell

if TYPE_CHECKING:
    from .profiles import BusinessProfile


HEADER_FILL = PatternFill("solid", fgColor="0F3D32")
HEADER_FONT = Font(color="FFFFFF", bold=True, size=10)
BODY_FONT = Font(size=10, color="111827")
BOLD_FONT = Font(size=10, bold=True, color="111827")
LINK_FONT = Font(size=10, color="0563C1", underline="single")
ZEBRA_FILL = PatternFill("solid", fgColor="F9FAFB")
THIN_SIDE = Side(style="thin", color="E5E7EB")
CELL_BORDER = Border(left=THIN_SIDE, right=THIN_SIDE, top=THIN_SIDE, bottom=THIN_SIDE)
STATUS_FILLS = {
    "Found (Contact + Price)": PatternFill("solid", fgColor="DCFCE7"),
    "Partial (Contact Only)": PatternFill("solid", fgColor="FEF9C3"),
    "Partial (Price Only)": PatternFill("solid", fgColor="FEF3C7"),
    "Needs Call": PatternFill("solid", fgColor="FEE2E2"),
}
STOPWORDS = {
    "and",
    "the",
    "of",
    "in",
    "to",
    "at",
    "by",
    "for",
    "with",
    "from",
    "sri",
    "lanka",
    "tour",
    "tours",
    "activity",
    "activities",
    "experience",
    "day",
    "trip",
    "walk",
}


@dataclass(frozen=True)
class ActivityRow:
    """Represents a single row extracted from the BSL Activities tab."""

    row_number: int
    area: str
    activity: str
    duration: str
    group_size: str
    included: str
    page_path: str
    slug_hints: tuple[str, ...] = field(default_factory=tuple)
    existing_phone: str = ""
    existing_email: str = ""
    existing_website: str = ""
    existing_custom_fields: dict[str, str] = field(default_factory=dict)

    @property
    def search_query(self) -> str:
        """Build a focused search query for the entity and optional location."""
        parts = [self.activity]
        if self.slug_hints:
            parts.extend(self.slug_hints[:2])
        if self.area and self.area.lower() not in self.activity.lower():
            parts.append(self.area)
        parts.append("Sri Lanka")
        return " ".join(parts)

    def build_search_query(self, country_name: str = "Sri Lanka", query_template: str = "") -> str:
        """Build a profile-aware search query (handles blank optional locations)."""
        if not query_template:
            parts = [self.activity]
            if self.slug_hints:
                parts.extend(self.slug_hints[:2])
            if self.area and self.area.lower() not in self.activity.lower():
                parts.append(self.area)
            if country_name and country_name.lower() not in self.activity.lower():
                parts.append(country_name)
            return " ".join(parts).strip()

        loc = self.area if (self.area and self.area.lower() not in self.activity.lower()) else ""
        hints = " ".join(self.slug_hints[:2])
        country = country_name if (country_name and country_name.lower() not in self.activity.lower()) else ""
        rendered = query_template.format(query=self.activity, slug_hints=hints, location=loc, country=country)
        return re.sub(r"\s+", " ", rendered).strip()


@dataclass
class EnrichedActivity:
    """Enriched lookup result for a single ActivityRow."""

    source: ActivityRow
    matched_name: str = ""
    email: str = ""
    phone: str = ""
    address: str = ""
    website: str = ""
    source_url: str = ""
    maps_url: str = ""
    public_price: str = ""
    currency: str = ""
    price_notes: str = ""
    price_source: str = ""
    search_query_used: str = ""
    provider: str = ""
    source_provider: str = ""
    source_type: str = ""
    place_id: str = ""
    confidence: str = "Low"
    error: str = ""
    alternatives: list[dict[str, str]] = field(default_factory=list)
    custom_fields: dict[str, str] = field(default_factory=dict)
    status_label_override: str = ""
    needs_call_override: bool | None = None

    @property
    def has_contact(self) -> bool:
        return bool(self.email or self.phone)

    @property
    def has_price(self) -> bool:
        return bool(self.public_price)

    @property
    def status(self) -> str:
        if self.status_label_override:
            return self.status_label_override
        if self.has_contact and self.has_price:
            return "Found (Contact + Price)"
        if self.has_contact:
            return "Partial (Contact Only)"
        if self.has_price:
            return "Partial (Price Only)"
        return "Needs Call"

    @property
    def needs_call(self) -> bool:
        if self.needs_call_override is not None:
            return self.needs_call_override
        return not (self.has_contact and self.has_price)


def extract_slug_hints(page_path: str, area: str, activity: str) -> tuple[str, ...]:
    """Extract extra operator or location tokens present in the URL slug but not the title."""
    if not page_path:
        return ()
    slug = page_path.rstrip("/").split("/")[-1]
    slug_tokens = [tok for tok in re.split(r"[^a-zA-Z0-9]+", slug.lower()) if len(tok) >= 3]
    existing_words = set(re.split(r"[^a-zA-Z0-9]+", f"{area} {activity}".lower()))
    hints: list[str] = []
    for token in slug_tokens:
        if token in existing_words or token in STOPWORDS:
            continue
        if token not in hints:
            hints.append(token)
    return tuple(hints)


def _find_activities_sheet(wb: openpyxl.Workbook) -> openpyxl.worksheet.worksheet.Worksheet:
    for name in wb.sheetnames:
        if name.strip().lower() == "activities":
            return wb[name]
    raise ValueError("Could not find an 'Activities' sheet in the uploaded Excel workbook.")


def _detect_header_row(ws: openpyxl.worksheet.worksheet.Worksheet) -> tuple[int, dict[str, int]]:
    for row_idx in range(1, min(ws.max_row, 15) + 1):
        col_map: dict[str, int] = {}
        for col_idx in range(1, ws.max_column + 1):
            val = ws.cell(row=row_idx, column=col_idx).value
            if isinstance(val, str):
                cleaned = val.strip().lower()
                if cleaned:
                    col_map[cleaned] = col_idx
        if "area" in col_map and "activity" in col_map:
            return row_idx, col_map
    raise ValueError("Could not locate header columns ('Area', 'Activity') in the Activities sheet.")


def _cell_str(ws: openpyxl.worksheet.worksheet.Worksheet, row_idx: int, col_idx: int | None) -> str:
    if col_idx is None:
        return ""
    val = ws.cell(row=row_idx, column=col_idx).value
    return str(val).strip() if val is not None else ""


def load_activities(source: str | Path | bytes | BytesIO) -> list[ActivityRow]:
    """Load activity rows from a BSL Tours Excel workbook."""
    if isinstance(source, (bytes, bytearray)):
        stream = BytesIO(source)
        wb = openpyxl.load_workbook(stream, data_only=True, read_only=False)
    elif isinstance(source, BytesIO):
        source.seek(0)
        wb = openpyxl.load_workbook(source, data_only=True, read_only=False)
    else:
        wb = openpyxl.load_workbook(Path(source), data_only=True, read_only=False)

    try:
        ws = _find_activities_sheet(wb)
        header_row, col_map = _detect_header_row(ws)

        area_col = col_map["area"]
        activity_col = col_map["activity"]
        duration_col = col_map.get("duration")
        group_col = col_map.get("group size")
        included_col = col_map.get("what our page says is included")
        page_col = col_map.get("page on our website")

        rows: list[ActivityRow] = []
        for row_idx in range(header_row + 1, ws.max_row + 1):
            area = _cell_str(ws, row_idx, area_col)
            activity = _cell_str(ws, row_idx, activity_col)
            if not area and not activity:
                continue
            if not activity:
                continue
            page_path = _cell_str(ws, row_idx, page_col)
            rows.append(
                ActivityRow(
                    row_number=row_idx,
                    area=area,
                    activity=activity,
                    duration=_cell_str(ws, row_idx, duration_col),
                    group_size=_cell_str(ws, row_idx, group_col),
                    included=_cell_str(ws, row_idx, included_col),
                    page_path=page_path,
                    slug_hints=extract_slug_hints(page_path, area, activity),
                )
            )
        return rows
    finally:
        wb.close()


def _is_csv_filename(filename: str) -> bool:
    return str(filename or "").lower().endswith(".csv")


def _suggest_column_mapping(
    headers: list[str],
    profile: BusinessProfile | None = None,
) -> dict[str, str]:
    """Auto-suggest semantic column mapping using profile field aliases."""
    default_aliases: dict[str, tuple[str, ...]] = {
        "name": ("activity", "company", "supplier", "exporter", "business", "property", "villa", "name"),
        "location": ("area", "location", "city", "district", "region"),
        "phone": ("phone", "telephone", "tel", "whatsapp", "mobile", "contact"),
        "email": ("email / website", "email", "e-mail", "mail"),
        "website": ("website", "web", "url", "site"),
        "contact_person": ("contact person", "contact name", "director", "owner"),
        "notes": ("what our page says is included", "notes", "certifications", "remarks", "description"),
        "main_products": ("main products", "products", "product list", "items"),
        "page_path": ("page on our website", "page"),
        "duration": ("duration",),
        "group_size": ("group size",),
    }
    aliases = (
        {**default_aliases, **profile.input.field_aliases}
        if (profile is not None and profile.input.field_aliases)
        else default_aliases
    )

    lower_headers = [(h, h.strip().lower()) for h in headers if h and h.strip()]
    mapping: dict[str, str] = {}
    used: set[str] = set()

    for field_key, candidates in aliases.items():
        # Exact match pass
        matched = ""
        for orig, low in lower_headers:
            if orig in used and field_key != "website":
                continue
            if low in candidates:
                matched = orig
                break
        # Substring fallback pass
        if not matched:
            for orig, low in lower_headers:
                if orig in used and field_key != "website":
                    continue
                if any(cand in low for cand in candidates):
                    matched = orig
                    break
        if matched:
            mapping[field_key] = matched
            # Allow combined "Email / Website" to map to both email and website
            if "email" in matched.lower() and "website" in matched.lower():
                continue
            used.add(matched)
    return mapping


def _read_csv_rows(content: bytes) -> tuple[list[str], list[tuple[int, dict[str, str]]]]:
    text = content.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(StringIO(text))
    headers = [h.strip() for h in (reader.fieldnames or []) if h is not None]
    rows: list[tuple[int, dict[str, str]]] = []
    for idx, rec in enumerate(reader, start=2):
        cleaned = {str(k).strip(): str(v or "").strip() for k, v in rec.items() if k is not None}
        if any(cleaned.values()):
            rows.append((idx, cleaned))
    return headers, rows


def _detect_generic_header_row(ws: openpyxl.worksheet.worksheet.Worksheet) -> tuple[int, list[str]]:
    best_row = 1
    best_headers: list[str] = []
    for row_idx in range(1, min(ws.max_row, 15) + 1):
        vals = [
            str(ws.cell(row=row_idx, column=col_idx).value or "").strip()
            for col_idx in range(1, ws.max_column + 1)
        ]
        non_empty = [v for v in vals if v]
        if len(non_empty) > len(best_headers):
            best_row = row_idx
            best_headers = non_empty
    return best_row, best_headers


def inspect_spreadsheet(
    content: bytes,
    filename: str = "workbook.xlsx",
    *,
    profile: BusinessProfile | None = None,
) -> dict[str, Any]:
    """Inspect any .xlsx or .csv file and return sheets, headers, row counts, and suggested mapping."""
    if _is_csv_filename(filename):
        headers, rows = _read_csv_rows(content)
        suggested = _suggest_column_mapping(headers, profile=profile)
        return {
            "filename": filename,
            "file_type": "csv",
            "sheets": [{"name": "CSV", "headers": headers, "row_count": len(rows), "suggested_mapping": suggested}],
            "selected_sheet": "CSV",
            "headers": headers,
            "suggested_mapping": suggested,
            "total_rows": len(rows),
        }

    wb = openpyxl.load_workbook(BytesIO(content), data_only=True, read_only=False)
    try:
        sheets_info: list[dict[str, Any]] = []
        preferred = (profile.input.default_sheet.lower() if (profile and profile.input.default_sheet) else "")
        selected_name = wb.sheetnames[0] if wb.sheetnames else ""
        for name in wb.sheetnames:
            ws = wb[name]
            hdr_row, headers = _detect_generic_header_row(ws)
            row_count = 0
            for r_idx in range(hdr_row + 1, ws.max_row + 1):
                if any(str(ws.cell(row=r_idx, column=c).value or "").strip() for c in range(1, min(ws.max_column, 12) + 1)):
                    row_count += 1
            suggested = _suggest_column_mapping(headers, profile=profile)
            sheets_info.append(
                {
                    "name": name,
                    "headers": headers,
                    "header_row": hdr_row,
                    "row_count": row_count,
                    "suggested_mapping": suggested,
                }
            )
            if preferred and name.strip().lower() == preferred:
                selected_name = name

        chosen = next((s for s in sheets_info if s["name"] == selected_name), sheets_info[0] if sheets_info else None)
        return {
            "filename": filename,
            "file_type": "xlsx",
            "sheets": sheets_info,
            "selected_sheet": chosen["name"] if chosen else "",
            "headers": chosen["headers"] if chosen else [],
            "suggested_mapping": chosen["suggested_mapping"] if chosen else {},
            "total_rows": chosen["row_count"] if chosen else 0,
        }
    finally:
        wb.close()


def _row_from_record(
    row_number: int,
    rec: dict[str, str],
    mapping: dict[str, str],
    profile: BusinessProfile | None,
) -> ActivityRow | None:
    sri_lanka_only = profile.phone_country_only if profile is not None else False
    name_col = mapping.get("name", "")
    name = rec.get(name_col, "").strip() if name_col else ""
    if not name:
        return None

    loc_col = mapping.get("location", "")
    location = rec.get(loc_col, "").strip() if loc_col else ""
    page_col = mapping.get("page_path", "")
    page_path = rec.get(page_col, "").strip() if page_col else ""
    dur_col = mapping.get("duration", "")
    grp_col = mapping.get("group_size", "")
    notes_col = mapping.get("notes", "")
    notes = rec.get(notes_col, "").strip() if notes_col else ""

    existing_phones: list[str] = []
    existing_emails: list[str] = []
    existing_websites: list[str] = []

    ph_col = mapping.get("phone", "")
    if ph_col and rec.get(ph_col):
        parsed_ph = split_multi_value_cell(rec[ph_col], sri_lanka_only=sri_lanka_only)
        existing_phones.extend(parsed_ph["phones"])
        if not existing_phones:
            existing_phones.append(rec[ph_col].strip())

    em_col = mapping.get("email", "")
    if em_col and rec.get(em_col):
        parsed_em = split_multi_value_cell(rec[em_col], sri_lanka_only=sri_lanka_only)
        existing_emails.extend(parsed_em["emails"])
        existing_websites.extend(parsed_em["websites"])

    web_col = mapping.get("website", "")
    if web_col and web_col != em_col and rec.get(web_col):
        parsed_web = split_multi_value_cell(rec[web_col], sri_lanka_only=sri_lanka_only)
        existing_websites.extend(w for w in parsed_web["websites"] if w not in existing_websites)
        existing_emails.extend(e for e in parsed_web["emails"] if e not in existing_emails)

    custom_existing: dict[str, str] = {}
    cp_col = mapping.get("contact_person", "")
    if cp_col and rec.get(cp_col):
        custom_existing["contact_person"] = rec[cp_col].strip()
    mp_col = mapping.get("main_products", "")
    if mp_col and rec.get(mp_col):
        custom_existing["main_products"] = rec[mp_col].strip()
    if notes and profile is not None and any(cf.key == "certifications" for cf in profile.extraction.custom_fields):
        custom_existing["certifications"] = notes

    return ActivityRow(
        row_number=row_number,
        area=location,
        activity=name,
        duration=rec.get(dur_col, "").strip() if dur_col else "",
        group_size=rec.get(grp_col, "").strip() if grp_col else "",
        included=notes,
        page_path=page_path,
        slug_hints=extract_slug_hints(page_path, location, name),
        existing_phone="; ".join(dict.fromkeys(existing_phones)),
        existing_email="; ".join(dict.fromkeys(existing_emails)),
        existing_website=existing_websites[0] if existing_websites else "",
        existing_custom_fields=custom_existing,
    )


def load_mapped_rows(
    source: str | Path | bytes | BytesIO,
    filename: str = "workbook.xlsx",
    *,
    sheet_name: str = "",
    column_mapping: dict[str, str] | None = None,
    profile: BusinessProfile | None = None,
) -> list[ActivityRow]:
    """Load ActivityRow items from any .xlsx or .csv using explicit or auto-suggested column mapping."""
    if isinstance(source, (bytes, bytearray)):
        raw_bytes = bytes(source)
    elif isinstance(source, BytesIO):
        source.seek(0)
        raw_bytes = source.read()
    else:
        path = Path(source)
        filename = filename or path.name
        raw_bytes = path.read_bytes()

    if _is_csv_filename(filename):
        headers, records = _read_csv_rows(raw_bytes)
        mapping = column_mapping or _suggest_column_mapping(headers, profile=profile)
        if not mapping.get("name"):
            raise ValueError("Could not identify the main entity/company/activity column in the CSV file.")
        rows: list[ActivityRow] = []
        for row_idx, rec in records:
            item = _row_from_record(row_idx, rec, mapping, profile)
            if item is not None:
                rows.append(item)
        return rows

    wb = openpyxl.load_workbook(BytesIO(raw_bytes), data_only=True, read_only=False)
    try:
        target_sheet = sheet_name.strip()
        if target_sheet and target_sheet in wb.sheetnames:
            ws = wb[target_sheet]
        elif profile is not None and profile.input.default_sheet:
            found = next((n for n in wb.sheetnames if n.strip().lower() == profile.input.default_sheet.lower()), "")
            ws = wb[found] if found else wb[wb.sheetnames[0]]
        else:
            ws = wb[wb.sheetnames[0]]

        hdr_row, _ = _detect_generic_header_row(ws)
        headers_by_col: dict[int, str] = {}
        for col_idx in range(1, ws.max_column + 1):
            val = str(ws.cell(row=hdr_row, column=col_idx).value or "").strip()
            if val:
                headers_by_col[col_idx] = val
        headers = list(headers_by_col.values())
        mapping = column_mapping or _suggest_column_mapping(headers, profile=profile)
        if not mapping.get("name"):
            raise ValueError("Could not locate the main name/company/activity column. Please map it explicitly.")

        rows = []
        for row_idx in range(hdr_row + 1, ws.max_row + 1):
            rec = {
                hdr: str(ws.cell(row=row_idx, column=col_idx).value or "").strip()
                for col_idx, hdr in headers_by_col.items()
            }
            if not any(rec.values()):
                continue
            item = _row_from_record(row_idx, rec, mapping, profile)
            if item is not None:
                rows.append(item)
        return rows
    finally:
        wb.close()


def _domain_label(url: str) -> str:
    return urlparse(url).netloc.lower().removeprefix("www.")


def _friendly_link_label(url: str, is_official: bool = False) -> str:
    if not url:
        return ""
    low = url.lower()
    if "facebook.com" in low:
        return "Facebook"
    if "instagram.com" in low:
        return "Instagram"
    if "tripadvisor." in low:
        return "TripAdvisor"
    if "viator.com" in low:
        return "Viator"
    if "getyourguide.com" in low or "gyg.me" in low:
        return "GetYourGuide"
    if "wa.me/" in low or "whatsapp.com" in low:
        return "WhatsApp"
    if "google.com/maps" in low or "maps.google." in low:
        return "Google Maps"
    if "openstreetmap.org" in low:
        return "OpenStreetMap"
    dom = _domain_label(url)
    if is_official and dom:
        return f"Website ({dom})"
    return dom or "Open Link"


def _maps_url_for_option(name: str, address: str, existing_url: str = "") -> str:
    if existing_url and ("google.com/maps" in existing_url.lower() or "maps.google." in existing_url.lower()):
        return existing_url
    q = " ".join(part for part in (name.strip(), address.strip()) if part).strip()
    if not q:
        return ""
    return f"https://www.google.com/maps/search/?api=1&query={quote_plus(q)}"


def _estimate_row_height(row_values: list[Any], col_widths: list[int]) -> float:
    max_lines = 1
    for idx, val in enumerate(row_values):
        text = str(val or "")
        if not text:
            continue
        width = max(col_widths[idx] - 2, 10)
        lines = 0
        for paragraph in text.splitlines():
            lines += max(1, (len(paragraph) + width - 1) // width)
        max_lines = max(max_lines, lines)
    return float(min(max(22, max_lines * 15 + 6), 165))


def _style_sheet(
    ws: openpyxl.worksheet.worksheet.Worksheet,
    headers: list[str],
    rows_data: list[list[Any]],
    status_col_idx: int | None = None,
    link_col_configs: dict[int, bool] | None = None,
    col_widths: dict[int, int] | None = None,
    bold_cols: set[int] | None = None,
) -> None:
    """Write headers and rows with clickable hyperlinks, readable wrapping, zebra shading, and borders."""
    link_col_configs = link_col_configs or {}
    col_widths = col_widths or {}
    bold_cols = bold_cols or set()

    ws.append(headers)
    ws.row_dimensions[1].height = 28
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.border = CELL_BORDER
        cell.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)

    resolved_widths: list[int] = []
    for col_idx, header in enumerate(headers, start=1):
        if col_idx in col_widths:
            resolved_widths.append(col_widths[col_idx])
        else:
            max_len = len(header)
            for row in rows_data[:200]:
                raw = row[col_idx - 1]
                if col_idx in link_col_configs and isinstance(raw, str) and raw.startswith("http"):
                    raw = _friendly_link_label(raw, is_official=link_col_configs[col_idx])
                max_len = max(max_len, min(len(str(raw or "")), 42))
            resolved_widths.append(max(11, min(max_len + 3, 42)))

    for r_offset, row_values in enumerate(rows_data, start=2):
        display_values: list[Any] = []
        hyperlink_targets: dict[int, str] = {}
        for col_idx, val in enumerate(row_values, start=1):
            if col_idx in link_col_configs and isinstance(val, str) and val.startswith(("http://", "https://")):
                hyperlink_targets[col_idx] = val
                display_values.append(_friendly_link_label(val, is_official=link_col_configs[col_idx]))
            else:
                display_values.append(val)

        ws.append(display_values)
        is_zebra = r_offset % 2 == 1
        for col_idx in range(1, len(headers) + 1):
            cell = ws.cell(row=r_offset, column=col_idx)
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            cell.border = CELL_BORDER
            if col_idx in hyperlink_targets:
                cell.hyperlink = hyperlink_targets[col_idx]
                cell.font = LINK_FONT
            elif col_idx in bold_cols:
                cell.font = BOLD_FONT
            else:
                cell.font = BODY_FONT
            if is_zebra and col_idx != status_col_idx:
                cell.fill = ZEBRA_FILL

        if status_col_idx is not None:
            status_cell = ws.cell(row=r_offset, column=status_col_idx)
            fill = STATUS_FILLS.get(str(status_cell.value or ""))
            if fill is not None:
                status_cell.fill = fill
                status_cell.font = BOLD_FONT

        ws.row_dimensions[r_offset].height = _estimate_row_height(display_values, resolved_widths)

    ws.freeze_panes = "D2" if len(headers) >= 4 else "B2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{max(1, len(rows_data) + 1)}"

    for col_idx, width in enumerate(resolved_widths, start=1):
        ws.column_dimensions[get_column_letter(col_idx)].width = width


def _truncate_notes(text: str, limit: int = 180) -> str:
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 3].rstrip() + "..."


def _format_alternatives_summary(alts: list[dict[str, str]], max_preview: int = 5) -> str:
    parts: list[str] = []
    for idx, alt in enumerate(alts[:max_preview], start=1):
        line_bits = [f"{idx}. {alt.get('name', '') or 'Option'}"]
        if alt.get("phone"):
            line_bits.append(alt["phone"])
        if alt.get("email"):
            line_bits.append(alt["email"])
        if alt.get("public_price"):
            price_str = f"{alt.get('currency', '')} {alt['public_price']}".strip()
            line_bits.append(price_str)
        link = alt.get("website") or alt.get("source_url") or ""
        if link:
            line_bits.append(_domain_label(link) or "Link")
        parts.append(" | ".join(line_bits))
    if len(alts) > max_preview:
        parts.append(f"... +{len(alts) - max_preview} more in 'All Supplier Options' tab")
    return "\n".join(parts)


def build_enriched_workbook(
    original_source: str | Path | bytes | BytesIO | None,
    results: list[EnrichedActivity],
    *,
    profile: BusinessProfile | None = None,
    source_filename: str = "",
) -> bytes:
    """Create an enriched .xlsx workbook preserving original tabs and adding lookup sheets."""
    is_csv_source = _is_csv_filename(source_filename) or (
        isinstance(original_source, (str, Path)) and _is_csv_filename(str(original_source))
    )
    if original_source is None or is_csv_source:
        wb = openpyxl.Workbook()
        wb.remove(wb.active)
    elif isinstance(original_source, (bytes, bytearray)):
        wb = openpyxl.load_workbook(BytesIO(original_source))
    elif isinstance(original_source, BytesIO):
        original_source.seek(0)
        wb = openpyxl.load_workbook(original_source)
    else:
        wb = openpyxl.load_workbook(Path(original_source))

    use_legacy = profile is None or profile.export.use_legacy_bsl_layout
    if not use_legacy and profile is not None:
        return _build_profile_workbook(wb, results, profile)

    for tab_name in ("Activity Public Data", "All Supplier Options", "Needs Call List", "Area Summary"):
        if tab_name in wb.sheetnames:
            del wb[tab_name]

    # 1. Activity Public Data
    ws_data = wb.create_sheet(title="Activity Public Data", index=0)
    data_headers = [
        "Excel Row",
        "Area",
        "Activity",
        "Status",
        "Matched Business / Venue",
        "Email",
        "Telephone / WhatsApp",
        "Public Cost",
        "Currency",
        "Website / Link",
        "Google Maps",
        "Address",
        "Other Reliable Suppliers (See All Options Tab)",
        "Price Context / Notes",
        "Duration",
        "Group Size",
        "Provider",
        "Confidence",
    ]
    data_rows = [
        [
            r.source.row_number,
            r.source.area,
            r.source.activity,
            r.status,
            r.matched_name,
            r.email,
            r.phone,
            r.public_price,
            r.currency,
            r.website or r.source_url,
            r.maps_url if r.maps_url != (r.website or r.source_url) else "",
            r.address,
            _format_alternatives_summary(r.alternatives),
            _truncate_notes(r.price_notes or r.error),
            r.source.duration,
            r.source.group_size,
            r.provider,
            r.confidence,
        ]
        for r in results
    ]
    _style_sheet(
        ws_data,
        data_headers,
        data_rows,
        status_col_idx=4,
        link_col_configs={10: True, 11: False},
        bold_cols={3},
        col_widths={
            1: 10,
            2: 15,
            3: 32,
            4: 22,
            5: 28,
            6: 26,
            7: 20,
            8: 12,
            9: 10,
            10: 24,
            11: 14,
            12: 32,
            13: 48,
            14: 38,
            15: 12,
            16: 12,
            17: 14,
            18: 12,
        },
    )

    # 2. All Supplier Options (1 row per reliable supplier/website found)
    ws_opts = wb.create_sheet(title="All Supplier Options", index=1)
    opts_headers = [
        "Excel Row",
        "Area",
        "Activity",
        "Option #",
        "Supplier / Venue Name",
        "Email",
        "Telephone / WhatsApp",
        "Public Cost",
        "Currency",
        "Website / Link",
        "Google Maps",
        "Address",
        "Source Type",
    ]
    opts_rows: list[list[Any]] = []
    for r in results:
        if r.matched_name or r.website or r.source_url or r.phone or r.email:
            opts_rows.append(
                [
                    r.source.row_number,
                    r.source.area,
                    r.source.activity,
                    1,
                    r.matched_name,
                    r.email,
                    r.phone,
                    r.public_price,
                    r.currency,
                    r.website or r.source_url or r.maps_url,
                    r.maps_url,
                    r.address,
                    r.source_type or f"Primary ({r.provider})",
                ]
            )
        for opt_idx, alt in enumerate(r.alternatives, start=2):
            alt_link = alt.get("website") or alt.get("source_url", "")
            alt_maps = _maps_url_for_option(alt.get("name", ""), alt.get("address", ""), alt_link)
            opts_rows.append(
                [
                    r.source.row_number,
                    r.source.area,
                    r.source.activity,
                    opt_idx,
                    alt.get("name", ""),
                    alt.get("email", ""),
                    alt.get("phone", ""),
                    alt.get("public_price", ""),
                    alt.get("currency", ""),
                    alt_link,
                    alt_maps,
                    alt.get("address", ""),
                    alt.get("source_type", "Reliable Option"),
                ]
            )
    _style_sheet(
        ws_opts,
        opts_headers,
        opts_rows,
        link_col_configs={10: True, 11: False},
        bold_cols={3, 5},
        col_widths={
            1: 10,
            2: 15,
            3: 32,
            4: 10,
            5: 32,
            6: 26,
            7: 20,
            8: 12,
            9: 10,
            10: 26,
            11: 14,
            12: 32,
            13: 20,
        },
    )

    # 3. Needs Call List
    ws_call = wb.create_sheet(title="Needs Call List", index=2)
    call_headers = [
        "Excel Row",
        "Area",
        "Activity",
        "Status",
        "Missing Info",
        "Matched Business / Venue",
        "Telephone / WhatsApp",
        "Email",
        "Website / Link",
        "Google Maps",
        "What We Know (Address / Notes)",
        "Other Reliable Options",
        "Call Outcome / Net Rate",
        "Called By / Date",
    ]
    call_rows: list[list[Any]] = []
    for r in results:
        if not r.needs_call:
            continue
        missing_parts: list[str] = []
        if not r.has_contact:
            missing_parts.append("Contact (Phone/Email)")
        elif not r.phone:
            missing_parts.append("Phone")
        if not r.has_price:
            missing_parts.append("Cost/Rate")
        call_rows.append(
            [
                r.source.row_number,
                r.source.area,
                r.source.activity,
                r.status,
                ", ".join(missing_parts),
                r.matched_name,
                r.phone,
                r.email,
                r.website or r.source_url,
                r.maps_url if r.maps_url != (r.website or r.source_url) else "",
                _truncate_notes(r.address or r.price_notes or r.source.included),
                _format_alternatives_summary(r.alternatives),
                "",
                "",
            ]
        )
    _style_sheet(
        ws_call,
        call_headers,
        call_rows,
        status_col_idx=4,
        link_col_configs={9: True, 10: False},
        bold_cols={3},
        col_widths={
            1: 10,
            2: 15,
            3: 32,
            4: 22,
            5: 22,
            6: 28,
            7: 20,
            8: 26,
            9: 24,
            10: 14,
            11: 34,
            12: 46,
            13: 24,
            14: 20,
        },
    )

    # 4. Area Summary
    ws_summary = wb.create_sheet(title="Area Summary", index=3)
    summary_headers = [
        "Area",
        "Total Activities",
        "Found (Contact + Price)",
        "Partial (Contact Only)",
        "Partial (Price Only)",
        "Needs Call (No Contact/Price)",
        "Emails Found",
        "Phones Found",
    ]
    counts: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for r in results:
        bucket = counts[r.source.area or "Unknown"]
        bucket["total"] += 1
        bucket[r.status] += 1
        if r.email:
            bucket["emails"] += 1
        if r.phone:
            bucket["phones"] += 1

    summary_rows: list[list[Any]] = []
    for area_name in sorted(counts.keys()):
        b = counts[area_name]
        summary_rows.append(
            [
                area_name,
                b["total"],
                b["Found (Contact + Price)"],
                b["Partial (Contact Only)"],
                b["Partial (Price Only)"],
                b["Needs Call"],
                b["emails"],
                b["phones"],
            ]
        )
    _style_sheet(ws_summary, summary_headers, summary_rows)

    output = BytesIO()
    wb.save(output)
    wb.close()
    return output.getvalue()


def _build_profile_workbook(
    wb: openpyxl.Workbook,
    results: list[EnrichedActivity],
    profile: BusinessProfile,
) -> bytes:
    """Build a dynamic multi-tab Excel workbook driven by any BusinessProfile."""
    primary_tab = profile.export.primary_sheet[:31]
    options_tab = profile.export.options_sheet[:31]
    action_tab = profile.export.needs_action_sheet[:31]
    summary_tab = profile.export.summary_sheet[:31]

    for tab_name in (primary_tab, options_tab, action_tab, summary_tab):
        if tab_name in wb.sheetnames:
            del wb[tab_name]

    custom_defs = list(profile.extraction.custom_fields)
    show_price = profile.extraction.extract_prices

    # 1. Primary Data Tab
    ws_data = wb.create_sheet(title=primary_tab, index=0)
    data_headers = [
        "Excel Row",
        "Location",
        "Business / Query",
        "Status",
        "Matched Name",
        "Email",
        "Phone / WhatsApp",
        "Website / Link",
        "Google Maps",
        "Address",
    ]
    if show_price:
        data_headers.extend(["Public Cost", "Currency"])
    data_headers.extend(cf.label for cf in custom_defs)
    data_headers.extend(["Other Reliable Options", "Link Type", "Provider", "Confidence"])

    link_col_map = {8: True, 9: False}
    data_rows: list[list[Any]] = []
    for r in results:
        row_vals: list[Any] = [
            r.source.row_number,
            r.source.area or profile.country_name,
            r.source.activity,
            r.status,
            r.matched_name,
            r.email,
            r.phone,
            r.website or r.source_url,
            r.maps_url if r.maps_url != (r.website or r.source_url) else "",
            r.address,
        ]
        if show_price:
            row_vals.extend([r.public_price, r.currency])
        for cf in custom_defs:
            row_vals.append(r.custom_fields.get(cf.key, ""))
        row_vals.extend([_format_alternatives_summary(r.alternatives), r.source_type, r.provider, r.confidence])
        data_rows.append(row_vals)
    _style_sheet(
        ws_data,
        data_headers,
        data_rows,
        status_col_idx=4,
        link_col_configs=link_col_map,
        bold_cols={3},
    )

    # 2. All Supplier Options
    ws_opts = wb.create_sheet(title=options_tab, index=1)
    opts_headers = [
        "Excel Row",
        "Location",
        "Business / Query",
        "Option #",
        "Supplier / Venue Name",
        "Email",
        "Phone / WhatsApp",
        "Website / Link",
        "Google Maps",
        "Address",
        "Source Type",
    ]
    opts_rows: list[list[Any]] = []
    for r in results:
        if r.matched_name or r.website or r.source_url or r.phone or r.email:
            opts_rows.append(
                [
                    r.source.row_number,
                    r.source.area or profile.country_name,
                    r.source.activity,
                    1,
                    r.matched_name,
                    r.email,
                    r.phone,
                    r.website or r.source_url or r.maps_url,
                    r.maps_url,
                    r.address,
                    r.source_type or f"Primary ({r.provider})",
                ]
            )
        for opt_idx, alt in enumerate(r.alternatives, start=2):
            alt_link = alt.get("website") or alt.get("source_url", "")
            alt_maps = _maps_url_for_option(alt.get("name", ""), alt.get("address", ""), alt_link)
            opts_rows.append(
                [
                    r.source.row_number,
                    r.source.area or profile.country_name,
                    r.source.activity,
                    opt_idx,
                    alt.get("name", ""),
                    alt.get("email", ""),
                    alt.get("phone", ""),
                    alt_link,
                    alt_maps,
                    alt.get("address", ""),
                    alt.get("source_type", "Reliable Option"),
                ]
            )
    _style_sheet(ws_opts, opts_headers, opts_rows, link_col_configs={8: True, 9: False}, bold_cols={3, 5})

    # 3. Needs Follow-up / Research List
    ws_call = wb.create_sheet(title=action_tab, index=2)
    call_headers = [
        "Excel Row",
        "Location",
        "Business / Query",
        "Status",
        "Missing Info",
        "Matched Name",
        "Phone / WhatsApp",
        "Email",
        "Website / Link",
        "Address / Notes",
        "Outcome / Notes",
        "Owner / Date",
    ]
    call_rows: list[list[Any]] = []
    for r in results:
        if not r.needs_call:
            continue
        missing: list[str] = []
        if not r.phone:
            missing.append("Phone")
        if not r.email:
            missing.append("Email")
        if not r.website:
            missing.append("Website")
        call_rows.append(
            [
                r.source.row_number,
                r.source.area or profile.country_name,
                r.source.activity,
                r.status,
                ", ".join(missing),
                r.matched_name,
                r.phone,
                r.email,
                r.website or r.source_url,
                _truncate_notes(r.address or r.source.included),
                "",
                "",
            ]
        )
    _style_sheet(ws_call, call_headers, call_rows, status_col_idx=4, link_col_configs={9: True}, bold_cols={3})

    # 4. Summary by Location
    ws_summary = wb.create_sheet(title=summary_tab, index=3)
    summary_headers = ["Location", "Total", "Complete", "Needs Action", "Emails Found", "Phones Found", "Websites Found"]
    counts: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for r in results:
        b = counts[r.source.area or profile.country_name or "Unknown"]
        b["total"] += 1
        if r.needs_call:
            b["needs_action"] += 1
        else:
            b["complete"] += 1
        if r.email:
            b["emails"] += 1
        if r.phone:
            b["phones"] += 1
        if r.website:
            b["websites"] += 1

    summary_rows = [
        [loc, b["total"], b["complete"], b["needs_action"], b["emails"], b["phones"], b["websites"]]
        for loc, b in sorted(counts.items())
    ]
    _style_sheet(ws_summary, summary_headers, summary_rows)

    output = BytesIO()
    wb.save(output)
    wb.close()
    return output.getvalue()
