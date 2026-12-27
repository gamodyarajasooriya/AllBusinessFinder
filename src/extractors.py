"""Extractors for public contact details, addresses, and prices from HTML and text."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import re
from typing import Any
from urllib.parse import unquote, urljoin, urlparse
from typing import TYPE_CHECKING

from bs4 import BeautifulSoup

if TYPE_CHECKING:
    from .profiles import BusinessProfile


EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,10}")
JUNK_EMAIL_DOMAINS = {
    "example.com",
    "example.org",
    "example.net",
    "domain.com",
    "domainame.com",
    "domainname.com",
    "yourdomain.com",
    "mysite.com",
    "company.com",
    "website.com",
    "email.com",
    "test.com",
    "mailinator.com",
    "sentry.io",
    "sentry.wixpress.com",
    "wixpress.com",
    "w3.org",
    "schema.org",
    "googleapis.com",
}
JUNK_EMAIL_LOCAL_RE = re.compile(
    r"^(?:test\d*|demo\d*|sample\d*|example\d*|placeholder|yourname|yourusername|johndoe|janedoe|user\d*|name|email)$",
    re.IGNORECASE,
)
JUNK_EMAIL_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".css", ".js")

WA_RE = re.compile(r"(?:wa\.me/|whatsapp\.com/send\?[^\"'\s]*phone=)(\+?\d{9,15})", re.IGNORECASE)
SL_PHONE_RE = re.compile(
    r"(?<!\d)(?:\+?94|0094|0)[\s\-./]?(?:7\d|11|21|23|24|25|26|27|31|32|33|34|35|36|37|38|41|45|47|51|52|54|55|57|63|65|66|67|81|91)[\s\-./]?\d{3}[\s\-./]?\d{4}(?!\d)"
)
INTL_PHONE_RE = re.compile(r"(?<!\d)\+\d{1,3}[\s\-]?\(?\d{1,4}\)?[\s\-]?\d{3,4}[\s\-]?\d{3,4}(?!\d)")

PRICE_RE = re.compile(
    r"(?P<prefix>(?<![A-Za-z])(?:US\s*\$|AU\s*\$|A\$|S\$|USD|AUD|SGD|GBP|EUR|LKR|Rupees?|Rs\.?|SLR)|[$£€])\s*(?P<num>\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)(?![\dA-Za-z])"
    r"|(?<![\dA-Za-z])(?P<num2>\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)\s*(?P<suffix>USD|AUD|SGD|GBP|EUR|LKR|Rupees?|Rs\.?)(?![A-Za-z])",
    re.IGNORECASE,
)
PRICE_CONTEXT_KEYWORDS = (
    "per person",
    "per pax",
    "per adult",
    "per child",
    "per group",
    "per jeep",
    "per boat",
    "per vehicle",
    "per day",
    "per hour",
    "hourly",
    "adult",
    "child",
    "foreign",
    "ticket",
    "entry",
    "entrance",
    "price",
    "rate",
    "cost",
    "fee",
    "starting",
    "tour",
    "safari",
    "package",
    "class",
    "lesson",
    "rental",
    "hire",
    "dive",
    "pp",
)
PRICE_EXCLUDE_NOISE = (
    "per night",
    "a night",
    "1 night",
    "2 nights",
    "3 nights",
    "4 nights",
    "including flight",
    "deposit",
    "slider",
    "surf retreat",
    "bus ",
    "bus fare",
    "bus ticket",
    "bus station",
    "airline",
    "airfare",
    "room rate",
    "solo trip",
    "itinerary",
    "example itineraries",
    "route &",
    "budget 202",
)
MULTI_DAY_RE = re.compile(r"\b(?:[5-9]|1\d|2\d)\s*[-–]?\s*(?:days?|nights?)\b", re.IGNORECASE)
GROUP_OR_CHARTER_RE = re.compile(r"\b(?:per\s+group|per\s+jeep|per\s+boat|per\s+vehicle|charter|catamaran|private\s+car|for\s+two)\b", re.IGNORECASE)
DUMMY_PHONE_TAILS = {
    "000000000",
    "111111111",
    "222222222",
    "999999999",
    "123456789",
    "987654321",
    "771234567",
    "711234567",
    "761234567",
}
DUMMY_PHONE_SUFFIXES = ("1234567", "0000000", "1111111", "9999999")
CURRENCY_MAP = {
    "$": "USD",
    "US$": "USD",
    "US $": "USD",
    "USD": "USD",
    "A$": "AUD",
    "AU$": "AUD",
    "AU $": "AUD",
    "AUD": "AUD",
    "S$": "SGD",
    "SGD": "SGD",
    "£": "GBP",
    "GBP": "GBP",
    "€": "EUR",
    "EUR": "EUR",
    "LKR": "LKR",
    "RS": "LKR",
    "RS.": "LKR",
    "SLR": "LKR",
    "RUPEE": "LKR",
    "RUPEES": "LKR",
}


def normalize_currency(raw_curr: str, context_text: str = "") -> str:
    """Normalize currency symbols/strings to standard 3-letter ISO codes."""
    cleaned = re.sub(r"\s+", " ", str(raw_curr or "").strip().upper())
    if "/" in cleaned:
        parts = [p.strip() for p in cleaned.split("/") if p.strip()]
        for part in parts:
            norm = CURRENCY_MAP.get(part, part)
            if context_text and norm.lower() in context_text.lower():
                return norm
        if parts:
            cleaned = parts[0]
    cleaned_nospace = cleaned.replace(" ", "")
    return CURRENCY_MAP.get(cleaned) or CURRENCY_MAP.get(cleaned_nospace) or cleaned


CERTIFICATION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("BRCGS", re.compile(r"\bBRCGS\b", re.IGNORECASE)),
    ("BRC", re.compile(r"\bBRC\b", re.IGNORECASE)),
    ("FSSC 22000", re.compile(r"\bFSSC(?:\s*22000)?\b", re.IGNORECASE)),
    ("ISO 22000", re.compile(r"\bISO\s*22000\b", re.IGNORECASE)),
    ("ISO 9001", re.compile(r"\bISO\s*9001\b", re.IGNORECASE)),
    ("ISO 14001", re.compile(r"\bISO\s*14001\b", re.IGNORECASE)),
    ("ISO", re.compile(r"\bISO\b", re.IGNORECASE)),
    ("HACCP", re.compile(r"\bHACCP\b", re.IGNORECASE)),
    ("GMP", re.compile(r"\bGMP\b", re.IGNORECASE)),
    ("USDA Organic", re.compile(r"\bUSDA(?:\s+Organic)?\b", re.IGNORECASE)),
    ("EU Organic", re.compile(r"\bEU\s+Organic\b", re.IGNORECASE)),
    ("JAS Organic", re.compile(r"\bJAS(?:\s+Organic)?\b", re.IGNORECASE)),
    ("Halal", re.compile(r"\bHalal\b", re.IGNORECASE)),
    ("Kosher", re.compile(r"\bKosher\b", re.IGNORECASE)),
    ("Fairtrade", re.compile(r"\bFair\s*trade\b", re.IGNORECASE)),
    ("Rainforest Alliance", re.compile(r"\bRainforest\s+Alliance\b", re.IGNORECASE)),
    ("PGI", re.compile(r"\bPGI\b", re.IGNORECASE)),
)
URL_TOKEN_RE = re.compile(r"(?:https?://)?(?:www\.)?[a-z0-9][a-z0-9\-]*(?:\.[a-z0-9\-]+)+(?:/[^\s,;)]*)?", re.IGNORECASE)
COMPANY_SUFFIX_RE = re.compile(
    r"\b(?:pvt\.?\s*ltd\.?|private\s+limited|limited|ltd\.?|co\.?\s*ltd\.?|inc\.?|llc|plc|corp\.?|corporation)\b",
    re.IGNORECASE,
)


def normalize_company_name(name: str) -> str:
    """Normalize a company/business name for fuzzy duplicate detection (e.g. 'H D D E S' == 'HDDES')."""
    text = str(name or "").lower()
    text = text.replace("&", " and ")
    text = re.sub(r"\([^)]*\)", " ", text)
    text = COMPANY_SUFFIX_RE.sub(" ", text)
    text = re.sub(r"[^a-z0-9]+", "", text)
    return text


def extract_certifications(text: str) -> list[str]:
    """Detect common industry quality/organic/export certifications mentioned in text."""
    found: list[str] = []
    source = str(text or "")
    for label, pattern in CERTIFICATION_PATTERNS:
        if label == "BRC" and "BRCGS" in found:
            continue
        if label == "ISO" and any(x.startswith("ISO ") for x in found):
            continue
        if pattern.search(source) and label not in found:
            found.append(label)
    return found


def split_multi_value_cell(raw: str, *, sri_lanka_only: bool = False) -> dict[str, list[str]]:
    """Split combined cells such as 'email@x.com / site.com' or '+94 11 / +94 77'."""
    out: dict[str, list[str]] = {"emails": [], "websites": [], "phones": [], "others": []}
    if not raw or not str(raw).strip():
        return out
    parts = [p.strip() for p in re.split(r"[\n;/|]+", str(raw)) if p.strip()]
    for part in parts:
        # Handle space-delimited email+domain inside a single chunk if present
        matched_any = False
        for em in EMAIL_RE.findall(part):
            cleaned_em = em.strip().lower()
            if _is_valid_email(cleaned_em) and cleaned_em not in out["emails"]:
                out["emails"].append(cleaned_em)
                matched_any = True
        for ph in extract_phones("", part, sri_lanka_only=sri_lanka_only):
            if ph not in out["phones"]:
                out["phones"].append(ph)
                matched_any = True
        if not out["phones"] and not matched_any:
            norm_ph = _normalize_phone(part)
            if norm_ph and (not sri_lanka_only or is_sri_lanka_phone(norm_ph)):
                if norm_ph not in out["phones"]:
                    out["phones"].append(norm_ph)
                    matched_any = True
        # Detect website URLs (avoid matching email domains)
        stripped_no_emails = EMAIL_RE.sub(" ", part)
        for raw_url in URL_TOKEN_RE.findall(stripped_no_emails):
            candidate = raw_url.strip(".,;:")
            if "@" in candidate or ".." in candidate:
                continue
            if re.match(r"^\d+(\.\d+)+$", candidate):
                continue
            tld = candidate.split("/")[0].rsplit(".", 1)[-1].lower()
            if not re.match(r"^[a-z]{2,10}$", tld):
                continue
            full = candidate if candidate.lower().startswith(("http://", "https://")) else f"https://{candidate}"
            if full not in out["websites"]:
                out["websites"].append(full)
                matched_any = True
        if not matched_any:
            out["others"].append(part)
    return out


def is_price_noise_text(text: str, profile: BusinessProfile | None = None) -> bool:
    """Return True if price context indicates noise based on active profile rules."""
    low = str(text or "").lower()
    if profile is None:
        return any(noise in low for noise in PRICE_EXCLUDE_NOISE) or bool(MULTI_DAY_RE.search(low))
    if any(noise in low for noise in profile.extraction.price_exclude_noise):
        return True
    if profile.extraction.multi_day_regex:
        if re.search(profile.extraction.multi_day_regex, low, flags=re.IGNORECASE):
            return True
    return False


def is_plausible_activity_price(
    amount: float,
    currency: str,
    context_text: str = "",
    profile: BusinessProfile | None = None,
) -> bool:
    """Filter out implausible prices using active profile thresholds."""
    if amount <= 0:
        return False
    if profile is None:
        if currency in ("INR", "₹", "SGD", "S$"):
            return False
        if currency == "LKR" and amount < 100:
            return False
        if currency in ("USD", "GBP", "EUR", "AUD") and amount < 3:
            return False
        if currency in ("USD", "GBP", "EUR", "AUD") and amount > 450 and not GROUP_OR_CHARTER_RE.search(context_text):
            return False
        if currency == "AUD" and amount > 450:
            return False
        return True

    if currency.upper() in profile.extraction.excluded_currencies:
        return False
    if currency == "LKR" and amount < profile.extraction.min_lkr_price:
        return False
    if currency in ("USD", "GBP", "EUR", "AUD"):
        if amount < profile.extraction.min_fx_price:
            return False
        group_pat = profile.extraction.group_or_charter_regex
        is_group = bool(group_pat and re.search(group_pat, context_text, flags=re.IGNORECASE))
        if amount > profile.extraction.max_fx_price and not is_group:
            return False
    return True


def is_sri_lanka_phone(phone: str) -> bool:
    """Return True if the phone number looks like a Sri Lankan landline/mobile (+94 or 0XX)."""
    digits = re.sub(r"\D", "", str(phone or ""))
    if not digits:
        return False
    if digits.startswith("94") and len(digits) == 11:
        return True
    if digits.startswith("0094") and len(digits) == 13:
        return True
    if digits.startswith("0") and len(digits) == 10:
        return True
    return False

RELEVANT_LINK_KEYWORDS = (
    "contact",
    "about",
    "rate",
    "price",
    "pricing",
    "ticket",
    "fee",
    "book",
    "tour",
    "safari",
    "package",
)


@dataclass
class ExtractedPageData:
    """Structured public details extracted from one or more web pages."""

    name: str = ""
    emails: list[str] = field(default_factory=list)
    phones: list[str] = field(default_factory=list)
    addresses: list[str] = field(default_factory=list)
    prices: list[tuple[str, str, str]] = field(default_factory=list)  # (amount, currency, snippet)
    custom_fields: dict[str, str] = field(default_factory=dict)


def _clean_whitespace(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _is_valid_email(email: str) -> bool:
    lowered = email.strip().lower()
    if any(lowered.endswith(ext) for ext in JUNK_EMAIL_EXTS):
        return False
    if "@" not in lowered:
        return False
    local, domain = lowered.rsplit("@", 1)
    if not local or "." not in domain:
        return False
    if domain in JUNK_EMAIL_DOMAINS or any(domain.endswith(f".{d}") for d in JUNK_EMAIL_DOMAINS):
        return False
    if re.search(r"(?:^|\.)sentry\d*\.", domain):
        return False
    if re.match(r"^[a-f0-9]{24,}$", local):
        return False
    if "noreply" in local or "no-reply" in local or "donotreply" in local:
        return False
    if JUNK_EMAIL_LOCAL_RE.match(local):
        return False
    return True


def extract_emails(html: str, text: str = "", site_domain: str = "") -> list[str]:
    """Extract and rank public email addresses from HTML and plain text."""
    found: list[str] = []
    seen: set[str] = set()

    def _add(candidate: str) -> None:
        decoded = unquote(candidate)
        cleaned = decoded.strip(".,;:<>\"'()[]{}\\ \t\r\n").lower()
        if cleaned and cleaned not in seen and _is_valid_email(cleaned):
            seen.add(cleaned)
            found.append(cleaned)

    if html:
        for match in re.findall(r"mailto:([^\"'?\s>]+)", html, flags=re.IGNORECASE):
            _add(match)
        for match in EMAIL_RE.findall(html):
            _add(match)
    if text:
        for match in EMAIL_RE.findall(text):
            _add(match)

    def _score(email: str) -> tuple[int, int]:
        local, domain = email.split("@", 1)
        domain_match = 0 if (site_domain and site_domain.lower() in domain) else 1
        prefix_rank = 0 if any(local.startswith(p) for p in ("info", "book", "reserv", "hello", "contact", "sales")) else 1
        return (domain_match, prefix_rank)

    return sorted(found, key=_score)


def _normalize_phone(raw: str) -> str:
    # Handle international formats with parenthesized trunk zero like "+94 (0)11 2385917"
    normalized_raw = re.sub(r"\(\s*0\s*\)", "", str(raw or ""))
    cleaned = re.sub(r"[^\d+]", "", normalized_raw)
    if cleaned.startswith("+940") and len(cleaned) >= 12:
        cleaned = "+94" + cleaned[4:]
    if cleaned.startswith("0094"):
        cleaned = "+94" + cleaned[4:]
    elif cleaned.startswith("94") and len(cleaned) >= 11:
        cleaned = "+" + cleaned
    elif cleaned.startswith("0") and len(cleaned) == 10:
        cleaned = "+94" + cleaned[1:]
    digits = re.sub(r"\D", "", cleaned)
    if len(digits) < 9 or len(digits) > 15:
        return ""
    tail9 = digits[-9:]
    if tail9 in DUMMY_PHONE_TAILS or any(digits.endswith(suf) for suf in DUMMY_PHONE_SUFFIXES):
        return ""
    if re.search(r"(\d)\1{6,}$", digits) or len(set(tail9)) <= 2:
        return ""
    if cleaned.startswith("+94") and len(cleaned) == 12:
        return f"+94 {cleaned[3:5]} {cleaned[5:8]} {cleaned[8:]}"
    return cleaned


def extract_phones(html: str, text: str = "", sri_lanka_only: bool = True) -> list[str]:
    """Extract Sri Lankan phone numbers and WhatsApp contacts."""
    found: list[str] = []
    seen_digits: set[str] = set()

    def _add(raw: str) -> None:
        normalized = _normalize_phone(raw)
        if not normalized:
            return
        if sri_lanka_only and not is_sri_lanka_phone(normalized):
            return
        digits = re.sub(r"\D", "", normalized)
        tail = digits[-9:]
        if tail not in seen_digits:
            seen_digits.add(tail)
            found.append(normalized)

    if html:
        for match in re.findall(r"tel:([+\d\s\-().]{8,22})", html, flags=re.IGNORECASE):
            _add(match)
        for match in WA_RE.findall(html):
            _add(match)

    combined = f"{text}\n{html}"
    for match in SL_PHONE_RE.findall(combined):
        _add(match)
    if not found and not sri_lanka_only:
        for match in INTL_PHONE_RE.findall(text):
            _add(match)

    return found


def _parse_json_ld_item(
    item: Any,
    out: ExtractedPageData,
    profile: BusinessProfile | None = None,
) -> None:
    if isinstance(item, list):
        for sub in item:
            _parse_json_ld_item(sub, out, profile=profile)
        return
    if not isinstance(item, dict):
        return

    if "@graph" in item:
        _parse_json_ld_item(item["@graph"], out, profile=profile)

    item_type = str(item.get("@type", "")).lower()
    if any(k in item_type for k in ("business", "organization", "hotel", "attraction", "product", "event", "trip", "place")):
        if not out.name and isinstance(item.get("name"), str):
            out.name = _clean_whitespace(item["name"])

    email = item.get("email")
    if isinstance(email, str) and _is_valid_email(email):
        cleaned = email.strip().lower()
        if cleaned not in out.emails:
            out.emails.append(cleaned)

    sri_lanka_only = profile.phone_country_only if profile is not None else True
    tel = item.get("telephone")
    if isinstance(tel, str):
        norm = _normalize_phone(tel)
        if norm and (not sri_lanka_only or is_sri_lanka_phone(norm)) and norm not in out.phones:
            out.phones.append(norm)

    addr = item.get("address")
    if isinstance(addr, str):
        cleaned_addr = _clean_whitespace(addr)
        if cleaned_addr and cleaned_addr not in out.addresses:
            out.addresses.append(cleaned_addr)
    elif isinstance(addr, dict):
        parts = [
            addr.get("streetAddress", ""),
            addr.get("addressLocality", ""),
            addr.get("addressRegion", ""),
            addr.get("postalCode", ""),
        ]
        joined = _clean_whitespace(", ".join(str(p).strip() for p in parts if p))
        if joined and joined not in out.addresses:
            out.addresses.append(joined)

    if profile is not None and not profile.extraction.extract_prices:
        return

    offers = item.get("offers")
    if isinstance(offers, dict):
        offers = [offers]
    if isinstance(offers, list):
        for offer in offers:
            if not isinstance(offer, dict):
                continue
            price = offer.get("price") or offer.get("lowPrice")
            currency = normalize_currency(str(offer.get("priceCurrency", "")).upper())
            if price is not None and str(price).strip() and currency:
                try:
                    val = float(str(price).replace(",", "").strip())
                except ValueError:
                    continue
                if not is_plausible_activity_price(val, currency, str(item.get("name", "")), profile=profile):
                    continue
                out.prices.append((str(price).strip(), currency, "Structured schema.org offer"))


def extract_json_ld(soup: BeautifulSoup, profile: BusinessProfile | None = None) -> ExtractedPageData:
    """Extract schema.org JSON-LD contact and offer metadata."""
    out = ExtractedPageData()
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw = script.string or script.get_text()
        if not raw:
            continue
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            continue
        _parse_json_ld_item(payload, out, profile=profile)
    return out


def extract_addresses(soup: BeautifulSoup, text: str = "") -> list[str]:
    """Extract street addresses from <address> tags or Sri Lanka address patterns."""
    found: list[str] = []
    for tag in soup.find_all("address"):
        cleaned = _clean_whitespace(tag.get_text(" ", strip=True))
        if 8 <= len(cleaned) <= 220 and cleaned not in found:
            found.append(cleaned)

    addr_pattern = re.compile(
        r"(?:No\.?\s*\d+[A-Za-z0-9/\-]*,\s*[A-Za-z0-9\s,.'\-]{5,90}(?:Road|Rd|Street|St|Lane|Ln|Avenue|Ave|Mawatha|Place|Sri Lanka))",
        re.IGNORECASE,
    )
    for match in addr_pattern.findall(text):
        cleaned = _clean_whitespace(match)
        if 10 <= len(cleaned) <= 180 and cleaned not in found:
            found.append(cleaned)
    return found


def extract_prices(
    text: str,
    max_items: int = 4,
    profile: BusinessProfile | None = None,
) -> list[tuple[str, str, str]]:
    """Extract candidate public prices along with surrounding context snippets."""
    if profile is not None and not profile.extraction.extract_prices:
        return []

    context_kws = (
        profile.extraction.price_context_keywords
        if (profile is not None and profile.extraction.price_context_keywords)
        else PRICE_CONTEXT_KEYWORDS
    )

    results: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str]] = set()
    clean_text = _clean_whitespace(text)

    for match in PRICE_RE.finditer(clean_text):
        raw_curr = (match.group("prefix") or match.group("suffix") or "").upper().strip()
        currency = normalize_currency(raw_curr, clean_text)
        amount = (match.group("num") or match.group("num2") or "").replace(",", "").strip()
        if not amount or not currency:
            continue
        try:
            val = float(amount)
        except ValueError:
            continue
        # Skip likely years mistaken for prices unless clearly LKR
        if currency != "LKR" and 1990 <= val <= 2035 and "." not in amount:
            continue

        start = max(0, match.start() - 60)
        end = min(len(clean_text), match.end() + 70)
        snippet = clean_text[start:end].strip()

        # Restrict keyword/noise checks to the current clause/sentence around the price
        pre = clean_text[start : match.start()]
        post = clean_text[match.end() : end]
        clause_start_offset = max(pre.rfind(". "), pre.rfind("; "), pre.rfind(" | "))
        if clause_start_offset != -1:
            pre = pre[clause_start_offset + 2 :]
        post_cuts = [idx for idx in (post.find(". "), post.find("; "), post.find(" | ")) if idx != -1]
        if post_cuts:
            post = post[: min(post_cuts)]
        clause_text = f"{pre} {match.group(0)} {post}"
        clause_lower = clause_text.lower()

        if is_price_noise_text(clause_lower, profile=profile):
            continue
        if not is_plausible_activity_price(val, currency, clause_lower, profile=profile):
            continue
        if not any(kw in clause_lower for kw in context_kws):
            continue

        key = (amount, currency)
        if key not in seen:
            seen.add(key)
            results.append((amount, currency, snippet))
            if len(results) >= max_items:
                break
    return results


def discover_relevant_links(
    base_url: str,
    soup: BeautifulSoup,
    limit: int = 3,
    profile: BusinessProfile | None = None,
) -> list[str]:
    """Find internal contact/pricing/about sub-pages worth scraping."""
    link_keywords = (
        profile.extraction.relevant_link_keywords
        if (profile is not None and profile.extraction.relevant_link_keywords)
        else RELEVANT_LINK_KEYWORDS
    )
    base_parsed = urlparse(base_url)
    candidates: list[tuple[int, str]] = []
    seen: set[str] = {base_url.rstrip("/")}

    for anchor in soup.find_all("a", href=True):
        href = str(anchor["href"]).strip()
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        full_url = urljoin(base_url, href).split("#")[0]
        parsed = urlparse(full_url)
        if parsed.scheme not in ("http", "https"):
            continue
        if parsed.netloc.lower() != base_parsed.netloc.lower():
            continue
        normalized = full_url.rstrip("/")
        if normalized in seen:
            continue

        link_text = _clean_whitespace(anchor.get_text(" ", strip=True)).lower()
        path_lower = parsed.path.lower()
        if any(ext in path_lower for ext in (".pdf", ".jpg", ".png", ".zip")):
            continue

        score = 99
        if "contact" in path_lower or "contact" in link_text:
            score = 0
        elif any(k in path_lower or k in link_text for k in ("price", "rate", "ticket", "fee", "pricing", "product", "catalog")):
            score = 1
        elif any(k in path_lower or k in link_text for k in link_keywords):
            score = 2

        if score < 99:
            seen.add(normalized)
            candidates.append((score, full_url))

    candidates.sort(key=lambda item: item[0])
    return [url for _, url in candidates[:limit]]


def _email_matches_blocked_domain(email: str, blocked_domains: tuple[str, ...]) -> bool:
    if "@" not in email or not blocked_domains:
        return False
    em_domain = email.rsplit("@", 1)[1].lower().strip()
    for pat in blocked_domains:
        clean_pat = pat.lower().strip().removeprefix("www.")
        if not clean_pat:
            continue
        if em_domain == clean_pat or em_domain.endswith(f".{clean_pat}"):
            return True
    return False


def extract_from_html(
    url: str,
    html: str,
    profile: BusinessProfile | None = None,
    *,
    is_directory: bool = False,
    exclude_email_domains: tuple[str, ...] = (),
) -> tuple[ExtractedPageData, list[str]]:
    """Parse an HTML document and return extracted data plus relevant internal links."""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg"]):
        if tag.name == "script" and tag.get("type") == "application/ld+json":
            continue
        tag.decompose()

    domain = urlparse(url).netloc.lower().removeprefix("www.")
    scoped_html = html
    blocked_email_domains = tuple(exclude_email_domains)
    if is_directory:
        for chrome_tag in soup(["header", "footer", "nav", "aside"]):
            chrome_tag.decompose()
        main_node = soup.find("main") or soup.find("article")
        if main_node is not None and len(_clean_whitespace(main_node.get_text(" ", strip=True))) >= 100:
            soup = main_node
        scoped_html = str(soup)
        blocked_email_domains = tuple(dict.fromkeys((*blocked_email_domains, domain)))

    ld_data = ExtractedPageData() if is_directory else extract_json_ld(soup, profile=profile)
    text = _clean_whitespace(soup.get_text(" ", strip=True))
    sri_lanka_only = profile.phone_country_only if profile is not None else True

    raw_emails = list(dict.fromkeys(ld_data.emails + extract_emails(scoped_html, text, site_domain="" if is_directory else domain)))
    emails = [e for e in raw_emails if not _email_matches_blocked_domain(e, blocked_email_domains)]
    phones = list(dict.fromkeys(ld_data.phones + extract_phones(scoped_html, text, sri_lanka_only=sri_lanka_only)))
    addresses = list(dict.fromkeys(ld_data.addresses + extract_addresses(soup, text)))
    prices = list(ld_data.prices) + [p for p in extract_prices(text, profile=profile) if p not in ld_data.prices]

    custom_fields: dict[str, str] = {}
    if profile is not None:
        requested_keys = {cf.key for cf in profile.extraction.custom_fields}
        if "certifications" in requested_keys:
            certs = extract_certifications(text)
            if certs:
                custom_fields["certifications"] = ", ".join(certs)

    title = ld_data.name
    if not title and soup.name != "main" and soup.name != "article" and getattr(soup, "title", None) and soup.title.string:
        title = _clean_whitespace(soup.title.string).split("|")[0].split("-")[0].strip()

    # Never crawl a directory site's own /contact or /about pages
    relevant_links = [] if is_directory else discover_relevant_links(url, soup, profile=profile)
    return (
        ExtractedPageData(
            name=title,
            emails=emails,
            phones=phones,
            addresses=addresses,
            prices=prices,
            custom_fields=custom_fields,
        ),
        relevant_links,
    )
