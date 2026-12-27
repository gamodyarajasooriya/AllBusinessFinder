"""Business profile and configurable API pricing loaders."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import re
from typing import Any


BASE_DIR = Path(__file__).resolve().parent.parent
PROFILES_DIR = BASE_DIR / "profiles"
DEFAULT_PRICING_PATH = BASE_DIR / "config" / "pricing.json"

VALID_STRATEGIES = ("free_only", "cost_optimized", "serper_first", "google_places_first")
VALID_GEMINI_MODES = ("off", "if_missing")
VALID_COMPLETION_MODES = ("contact_and_price", "phone_and_digital", "contact_only")


@dataclass(frozen=True)
class CustomFieldDef:
    """Definition of a profile-specific extracted/exported field."""

    key: str
    label: str


@dataclass(frozen=True)
class InputConfig:
    """Flexible Excel/CSV input mapping configuration."""

    default_sheet: str = ""
    query_template: str = "{query} {location} {country}"
    location_required: bool = False
    field_aliases: dict[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True)
class SearchRulesConfig:
    """Domain filtering, directory trust, and locality matching rules."""

    excluded_domains: tuple[str, ...] = ()
    aggregator_domains: tuple[str, ...] = ()
    trusted_directory_domains: tuple[str, ...] = ()
    editorial_path_segments: tuple[str, ...] = ()
    relevance_stopwords: frozenset[str] = field(default_factory=frozenset)
    generic_place_words: frozenset[str] = field(default_factory=frozenset)
    area_clusters: dict[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True)
class ExtractionConfig:
    """HTML/text/price/AI extraction rules for a business profile."""

    extract_prices: bool = True
    relevant_link_keywords: tuple[str, ...] = ()
    price_context_keywords: tuple[str, ...] = ()
    price_exclude_noise: tuple[str, ...] = ()
    multi_day_regex: str = ""
    group_or_charter_regex: str = ""
    excluded_currencies: tuple[str, ...] = ()
    min_lkr_price: float = 50.0
    min_fx_price: float = 1.0
    max_fx_price: float = 50000.0
    custom_fields: tuple[CustomFieldDef, ...] = ()
    gemini_prompt_template: str = ""


@dataclass(frozen=True)
class CompletionConfig:
    """Defines what counts as 'Complete' vs. 'Partial' vs. 'Needs Action'."""

    mode: str = "contact_and_price"
    complete_label: str = "Found (Contact + Price)"
    partial_contact_label: str = "Partial (Contact Only)"
    partial_price_label: str = "Partial (Price Only)"
    missing_label: str = "Needs Call"


@dataclass(frozen=True)
class CacheTTLConfig:
    """Configurable TTL rules in days/hours (APIs do not supply expiry dates)."""

    prices: int = 7
    contacts: int = 30
    discovery: int = 14
    google_places_temp_hours: int = 24
    google_places_coords_days: int = 30


@dataclass(frozen=True)
class ExportConfig:
    """Excel export sheet titles and layout selector."""

    use_legacy_bsl_layout: bool = False
    primary_sheet: str = "Public Data"
    options_sheet: str = "All Supplier Options"
    needs_action_sheet: str = "Needs Call List"
    summary_sheet: str = "Location Summary"


@dataclass(frozen=True)
class BusinessProfile:
    """Complete, validated configuration for a business/industry vertical."""

    profile_id: str
    display_name: str
    description: str
    country_name: str
    country_code: str
    language: str
    phone_country_only: bool
    default_strategy: str
    allowed_strategies: tuple[str, ...]
    use_gemini: str
    allow_fallback_on_limit: bool
    max_alt_scrapes: int
    skip_known_website_search: bool
    fill_missing_only: bool
    input: InputConfig
    search: SearchRulesConfig
    extraction: ExtractionConfig
    completion: CompletionConfig
    cache_ttl_days: CacheTTLConfig
    export: ExportConfig
    profile_version: str
    suggested_keywords: tuple[str, ...] = ()

    def evaluate_status(
        self,
        *,
        has_phone: bool,
        has_email: bool,
        has_website: bool,
        has_price: bool,
    ) -> tuple[str, bool]:
        """Return (status_label, needs_action) using this profile's completion rule."""
        has_contact = has_phone or has_email
        mode = self.completion.mode
        if mode == "phone_and_digital":
            if has_phone and (has_email or has_website):
                return self.completion.complete_label, False
            if has_contact or has_website:
                return self.completion.partial_contact_label, True
            if has_price:
                return self.completion.partial_price_label, True
            return self.completion.missing_label, True
        if mode == "contact_only":
            if has_contact:
                return self.completion.complete_label, False
            if has_price:
                return self.completion.partial_price_label, True
            return self.completion.missing_label, True
        # Default: contact_and_price (BSL Tours legacy behavior)
        if has_contact and has_price:
            return self.completion.complete_label, False
        if has_contact:
            return self.completion.partial_contact_label, True
        if has_price:
            return self.completion.partial_price_label, True
        return self.completion.missing_label, True

    def requested_fields_signature(self) -> str:
        """Stable short hash of fields requested by this profile (used in cache keys)."""
        payload = {
            "extract_prices": self.extraction.extract_prices,
            "custom_fields": [cf.key for cf in self.extraction.custom_fields],
            "completion_mode": self.completion.mode,
            "phone_country_only": self.phone_country_only,
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:10]

    def to_summary_dict(self) -> dict[str, Any]:
        """Compact metadata for API/UI dropdowns."""
        return {
            "profile_id": self.profile_id,
            "display_name": self.display_name,
            "description": self.description,
            "country_name": self.country_name,
            "country_code": self.country_code,
            "default_strategy": self.default_strategy,
            "allowed_strategies": list(self.allowed_strategies),
            "use_gemini": self.use_gemini,
            "allow_fallback_on_limit": self.allow_fallback_on_limit,
            "max_alt_scrapes": self.max_alt_scrapes,
            "skip_known_website_search": self.skip_known_website_search,
            "fill_missing_only": self.fill_missing_only,
            "completion_mode": self.completion.mode,
            "custom_fields": [{"key": cf.key, "label": cf.label} for cf in self.extraction.custom_fields],
            "suggested_keywords": list(self.suggested_keywords),
            "profile_version": self.profile_version,
        }


def compute_profile_version(raw_dict: dict[str, Any]) -> str:
    """Compute a deterministic short hash of the profile configuration."""
    canonical = json.dumps(raw_dict, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


def profile_from_dict(raw: dict[str, Any]) -> BusinessProfile:
    """Validate and construct a BusinessProfile from a raw dictionary."""
    profile_id = str(raw.get("profile_id") or "").strip()
    if not profile_id:
        raise ValueError("Profile is missing required 'profile_id'.")

    default_strategy = str(raw.get("default_strategy") or "cost_optimized").strip()
    if default_strategy not in VALID_STRATEGIES:
        raise ValueError(f"Invalid default_strategy '{default_strategy}' in profile '{profile_id}'.")

    allowed_raw = raw.get("allowed_strategies") or list(VALID_STRATEGIES)
    allowed = tuple(s for s in allowed_raw if s in VALID_STRATEGIES)
    if not allowed:
        raise ValueError(f"Profile '{profile_id}' has no valid allowed_strategies.")
    if default_strategy not in allowed:
        raise ValueError(
            f"default_strategy '{default_strategy}' must be included in allowed_strategies for '{profile_id}'."
        )

    use_gemini = str(raw.get("use_gemini") or "if_missing").strip()
    if use_gemini not in VALID_GEMINI_MODES:
        raise ValueError(f"Invalid use_gemini '{use_gemini}' in profile '{profile_id}'.")

    comp_raw = raw.get("completion") or {}
    comp_mode = str(comp_raw.get("mode") or "contact_and_price").strip()
    if comp_mode not in VALID_COMPLETION_MODES:
        raise ValueError(f"Invalid completion.mode '{comp_mode}' in profile '{profile_id}'.")

    inp_raw = raw.get("input") or {}
    aliases = {
        str(k): tuple(str(v).lower().strip() for v in vals)
        for k, vals in (inp_raw.get("field_aliases") or {}).items()
    }

    srch_raw = raw.get("search") or {}
    clusters = {
        str(k).lower().strip(): tuple(str(v).lower().strip() for v in vals)
        for k, vals in (srch_raw.get("area_clusters") or {}).items()
    }

    ext_raw = raw.get("extraction") or {}
    custom_fields = tuple(
        CustomFieldDef(key=str(cf["key"]).strip(), label=str(cf.get("label") or cf["key"]).strip())
        for cf in (ext_raw.get("custom_fields") or [])
        if isinstance(cf, dict) and cf.get("key")
    )

    ttl_raw = raw.get("cache_ttl_days") or {}
    exp_raw = raw.get("export") or {}

    return BusinessProfile(
        profile_id=profile_id,
        display_name=str(raw.get("display_name") or profile_id).strip(),
        description=str(raw.get("description") or "").strip(),
        country_name=str(raw.get("country_name") or "Sri Lanka").strip(),
        country_code=str(raw.get("country_code") or "lk").strip().lower(),
        language=str(raw.get("language") or "en").strip().lower(),
        phone_country_only=bool(raw.get("phone_country_only", False)),
        default_strategy=default_strategy,
        allowed_strategies=allowed,
        use_gemini=use_gemini,
        allow_fallback_on_limit=bool(raw.get("allow_fallback_on_limit", True)),
        max_alt_scrapes=max(0, int(raw.get("max_alt_scrapes", 3))),
        skip_known_website_search=bool(raw.get("skip_known_website_search", True)),
        fill_missing_only=bool(raw.get("fill_missing_only", True)),
        input=InputConfig(
            default_sheet=str(inp_raw.get("default_sheet") or "").strip(),
            query_template=str(inp_raw.get("query_template") or "{query} {location} {country}").strip(),
            location_required=bool(inp_raw.get("location_required", False)),
            field_aliases=aliases,
        ),
        search=SearchRulesConfig(
            excluded_domains=tuple(str(d).lower().strip() for d in (srch_raw.get("excluded_domains") or ())),
            aggregator_domains=tuple(str(d).lower().strip() for d in (srch_raw.get("aggregator_domains") or ())),
            trusted_directory_domains=tuple(
                str(d).lower().strip() for d in (srch_raw.get("trusted_directory_domains") or ())
            ),
            editorial_path_segments=tuple(
                str(s).lower().strip() for s in (srch_raw.get("editorial_path_segments") or ())
            ),
            relevance_stopwords=frozenset(
                str(w).lower().strip() for w in (srch_raw.get("relevance_stopwords") or ())
            ),
            generic_place_words=frozenset(
                str(w).lower().strip() for w in (srch_raw.get("generic_place_words") or ())
            ),
            area_clusters=clusters,
        ),
        extraction=ExtractionConfig(
            extract_prices=bool(ext_raw.get("extract_prices", True)),
            relevant_link_keywords=tuple(
                str(k).lower().strip() for k in (ext_raw.get("relevant_link_keywords") or ())
            ),
            price_context_keywords=tuple(
                str(k).lower().strip() for k in (ext_raw.get("price_context_keywords") or ())
            ),
            price_exclude_noise=tuple(
                str(k).lower().strip() for k in (ext_raw.get("price_exclude_noise") or ())
            ),
            multi_day_regex=str(ext_raw.get("multi_day_regex") or ""),
            group_or_charter_regex=str(ext_raw.get("group_or_charter_regex") or ""),
            excluded_currencies=tuple(
                str(c).upper().strip() for c in (ext_raw.get("excluded_currencies") or ())
            ),
            min_lkr_price=float(ext_raw.get("min_lkr_price", 50.0)),
            min_fx_price=float(ext_raw.get("min_fx_price", 1.0)),
            max_fx_price=float(ext_raw.get("max_fx_price", 50000.0)),
            custom_fields=custom_fields,
            gemini_prompt_template=str(ext_raw.get("gemini_prompt_template") or ""),
        ),
        completion=CompletionConfig(
            mode=comp_mode,
            complete_label=str(comp_raw.get("complete_label") or "Complete").strip(),
            partial_contact_label=str(comp_raw.get("partial_contact_label") or "Partial (Contact Only)").strip(),
            partial_price_label=str(comp_raw.get("partial_price_label") or "Partial (Price Only)").strip(),
            missing_label=str(comp_raw.get("missing_label") or "Needs Call").strip(),
        ),
        cache_ttl_days=CacheTTLConfig(
            prices=max(1, int(ttl_raw.get("prices", 7))),
            contacts=max(1, int(ttl_raw.get("contacts", 30))),
            discovery=max(1, int(ttl_raw.get("discovery", 14))),
            google_places_temp_hours=max(0, int(ttl_raw.get("google_places_temp_hours", 24))),
            google_places_coords_days=min(30, max(0, int(ttl_raw.get("google_places_coords_days", 30)))),
        ),
        export=ExportConfig(
            use_legacy_bsl_layout=bool(exp_raw.get("use_legacy_bsl_layout", False)),
            primary_sheet=str(exp_raw.get("primary_sheet") or "Public Data").strip(),
            options_sheet=str(exp_raw.get("options_sheet") or "All Supplier Options").strip(),
            needs_action_sheet=str(exp_raw.get("needs_action_sheet") or "Needs Call List").strip(),
            summary_sheet=str(exp_raw.get("summary_sheet") or "Location Summary").strip(),
        ),
        profile_version=compute_profile_version(raw),
        suggested_keywords=tuple(
            str(k).strip() for k in (raw.get("suggested_keywords") or ()) if str(k).strip()
        ),
    )


def load_profile(profile_id: str, profiles_dir: Path | str = PROFILES_DIR) -> BusinessProfile:
    """Load a BusinessProfile JSON file by profile_id."""
    folder = Path(profiles_dir)
    path = folder / f"{profile_id}.json"
    if not path.exists():
        raise FileNotFoundError(f"Business profile '{profile_id}' not found at {path}.")
    raw = json.loads(path.read_text(encoding="utf-8"))
    return profile_from_dict(raw)


def list_profiles(profiles_dir: Path | str = PROFILES_DIR) -> list[BusinessProfile]:
    """Load and return all valid BusinessProfile JSON configs sorted by profile_id."""
    folder = Path(profiles_dir)
    if not folder.exists():
        return []
    items: list[BusinessProfile] = []
    for path in sorted(folder.glob("*.json")):
        raw = json.loads(path.read_text(encoding="utf-8"))
        items.append(profile_from_dict(raw))
    return items


def get_default_profile(profiles_dir: Path | str = PROFILES_DIR) -> BusinessProfile:
    """Return the default BSL Tours profile (backward compatibility)."""
    return load_profile("bsl_tours", profiles_dir=profiles_dir)


def load_pricing_config(pricing_path: Path | str = DEFAULT_PRICING_PATH) -> dict[str, Any]:
    """Load configurable provider unit cost definitions."""
    path = Path(pricing_path)
    if not path.exists():
        return {"currency": "USD", "providers": {}}
    return json.loads(path.read_text(encoding="utf-8"))


def get_unit_cost_usd(
    provider: str,
    endpoint: str,
    pricing_config: dict[str, Any] | None = None,
) -> float:
    """Return configured USD unit cost for a (provider, endpoint) pair."""
    cfg = pricing_config if pricing_config is not None else load_pricing_config()
    prov = (cfg.get("providers") or {}).get(provider) or {}
    ep = prov.get(endpoint) or {}
    try:
        return float(ep.get("unit_cost_usd", 0.0))
    except (TypeError, ValueError):
        return 0.0


def slugify_profile_id(text: str) -> str:
    """Convert a display name into a safe lowercase profile_id slug."""
    cleaned = re.sub(r"[^a-z0-9]+", "_", str(text or "").strip().lower()).strip("_")
    return cleaned[:48]


def load_profile_raw(profile_id: str, profiles_dir: Path | str = PROFILES_DIR) -> dict[str, Any]:
    """Load the raw JSON dictionary for a profile."""
    safe_id = slugify_profile_id(profile_id)
    if not safe_id:
        raise FileNotFoundError("Invalid profile_id.")
    path = Path(profiles_dir) / f"{safe_id}.json"
    if not path.exists():
        raise FileNotFoundError(f"Business profile '{profile_id}' not found.")
    return json.loads(path.read_text(encoding="utf-8"))


def _split_csv_items(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    return [part.strip() for part in re.split(r"[,;\n]+", str(raw or "")) if part.strip()]


def build_profile_dict_from_form(
    data: dict[str, Any],
    *,
    base_profile_id: str = "spices_wholesale",
    profiles_dir: Path | str = PROFILES_DIR,
) -> dict[str, Any]:
    """Build a validated profile JSON dict from simple UI form fields + a starter template."""
    display_name = str(data.get("display_name") or "").strip()
    if not display_name:
        raise ValueError("Profile display name is required.")

    profile_id = slugify_profile_id(str(data.get("profile_id") or display_name))
    if not profile_id:
        raise ValueError("Could not derive a valid profile ID from the name.")

    folder = Path(profiles_dir)
    template_path = folder / f"{slugify_profile_id(base_profile_id)}.json"
    if template_path.exists():
        raw = json.loads(template_path.read_text(encoding="utf-8"))
    else:
        raw = json.loads((folder / "spices_wholesale.json").read_text(encoding="utf-8"))

    raw["profile_id"] = profile_id
    raw["display_name"] = display_name
    raw["description"] = str(data.get("description") or f"Custom profile for {display_name}.").strip()
    raw["country_name"] = str(data.get("country_name") or raw.get("country_name") or "Sri Lanka").strip()
    raw["country_code"] = str(data.get("country_code") or raw.get("country_code") or "lk").strip().lower()[:4]
    raw["phone_country_only"] = bool(data.get("phone_country_only", raw.get("phone_country_only", False)))

    default_strategy = str(data.get("default_strategy") or raw.get("default_strategy") or "cost_optimized").strip()
    if default_strategy not in VALID_STRATEGIES:
        raise ValueError(f"Invalid default_strategy '{default_strategy}'.")
    raw["default_strategy"] = default_strategy
    raw["allowed_strategies"] = list(VALID_STRATEGIES)

    raw["use_gemini"] = str(data.get("use_gemini") or raw.get("use_gemini") or "if_missing").strip()
    if raw["use_gemini"] not in VALID_GEMINI_MODES:
        raw["use_gemini"] = "if_missing"

    if "allow_fallback_on_limit" in data:
        raw["allow_fallback_on_limit"] = bool(data["allow_fallback_on_limit"])
    if "fill_missing_only" in data:
        raw["fill_missing_only"] = bool(data["fill_missing_only"])

    # Suggested keywords for searchable dropdown
    if "suggested_keywords" in data:
        raw["suggested_keywords"] = _split_csv_items(data.get("suggested_keywords"))

    # Search rules
    srch = raw.setdefault("search", {})
    if "trusted_directory_domains" in data:
        srch["trusted_directory_domains"] = [d.lower().removeprefix("www.") for d in _split_csv_items(data.get("trusted_directory_domains"))]
    if "excluded_domains" in data:
        srch["excluded_domains"] = [d.lower().removeprefix("www.") for d in _split_csv_items(data.get("excluded_domains"))]

    # Extraction rules
    ext = raw.setdefault("extraction", {})
    extract_prices = bool(data.get("extract_prices", ext.get("extract_prices", True)))
    ext["extract_prices"] = extract_prices

    if data.get("allow_nightly_rates") is True:
        noise = [n for n in (ext.get("price_exclude_noise") or []) if "night" not in n.lower() and "room rate" not in n.lower()]
        ext["price_exclude_noise"] = noise
        ctx = list(ext.get("price_context_keywords") or [])
        for kw in ("per night", "nightly", "room rate"):
            if kw not in ctx:
                ctx.append(kw)
        ext["price_context_keywords"] = ctx
    elif data.get("allow_nightly_rates") is False:
        noise = list(ext.get("price_exclude_noise") or [])
        for kw in ("per night", "a night", "room rate"):
            if kw not in noise:
                noise.append(kw)
        ext["price_exclude_noise"] = noise

    if "custom_fields" in data:
        cf_items = _split_csv_items(data.get("custom_fields"))
        parsed_cfs: list[dict[str, str]] = []
        seen_keys: set[str] = set()
        for item in cf_items:
            key = slugify_profile_id(item)
            if key and key not in seen_keys:
                seen_keys.add(key)
                parsed_cfs.append({"key": key, "label": item})
        ext["custom_fields"] = parsed_cfs

    # Auto-rebuild Gemini prompt so custom fields are always extracted
    cf_keys = [cf["key"] for cf in (ext.get("custom_fields") or [])]
    all_keys = ["matched_name", "email", "phone", "address"] + cf_keys
    if extract_prices:
        all_keys.extend(["public_price", "currency", "price_notes"])
    ext["gemini_prompt_template"] = (
        f"Extract ONLY publicly stated facts from the text below for the {{country}} business/listing '{{query}}' in '{{location}}'. "
        f"Do NOT invent or guess any email, phone, address, name, or price.\n"
        f"Return strict JSON with keys: {', '.join(all_keys)}.\n"
        f"Use empty string '' for any field not clearly present in the text.\n\nTEXT:\n{{context_text}}"
    )

    # Completion rule
    comp = raw.setdefault("completion", {})
    comp_mode = str(data.get("completion_mode") or comp.get("mode") or "phone_and_digital").strip()
    if comp_mode not in VALID_COMPLETION_MODES:
        raise ValueError(f"Invalid completion_mode '{comp_mode}'.")
    comp["mode"] = comp_mode
    if comp_mode == "contact_and_price":
        comp["complete_label"] = "Found (Contact + Price)"
        comp["partial_contact_label"] = "Partial (Contact Only)"
        comp["partial_price_label"] = "Partial (Price Only)"
        comp["missing_label"] = "Needs Call"
    elif comp_mode == "contact_only":
        comp["complete_label"] = "Complete (Contact Found)"
        comp["partial_contact_label"] = "Partial (Contact Only)"
        comp["partial_price_label"] = "Partial (Info Only)"
        comp["missing_label"] = "Needs Follow-up"
    else:
        comp["complete_label"] = "Complete (Phone + Email/Site)"
        comp["partial_contact_label"] = "Partial (Contact Only)"
        comp["partial_price_label"] = "Partial (Info Only)"
        comp["missing_label"] = "Needs Research"

    # Export sheet names (non-legacy for custom profiles)
    exp = raw.setdefault("export", {})
    if profile_id != "bsl_tours":
        exp["use_legacy_bsl_layout"] = False
        short = re.sub(r"[^A-Za-z0-9 ]+", "", display_name).strip()[:18] or "Business"
        exp["primary_sheet"] = f"{short} Data"
        exp["options_sheet"] = "All Supplier Options"
        exp["needs_action_sheet"] = "Needs Follow-up List"
        exp["summary_sheet"] = "Location Summary"

    # Validate before returning
    profile_from_dict(raw)
    return raw


def save_profile(raw: dict[str, Any], profiles_dir: Path | str = PROFILES_DIR) -> BusinessProfile:
    """Validate and persist a BusinessProfile JSON file."""
    profile = profile_from_dict(raw)
    folder = Path(profiles_dir)
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{profile.profile_id}.json"
    target.write_text(json.dumps(raw, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return profile


def delete_profile(profile_id: str, profiles_dir: Path | str = PROFILES_DIR) -> None:
    """Delete a custom profile JSON file (protects the built-in bsl_tours default)."""
    safe_id = slugify_profile_id(profile_id)
    if safe_id == "bsl_tours":
        raise ValueError("The default 'bsl_tours' profile cannot be deleted.")
    target = Path(profiles_dir) / f"{safe_id}.json"
    if not target.exists():
        raise FileNotFoundError(f"Business profile '{profile_id}' not found.")
    target.unlink()
