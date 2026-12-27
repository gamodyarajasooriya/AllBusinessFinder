"""Search providers, website scraper, and optional Gemini extraction."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import json
import os
import re
import time
from typing import TYPE_CHECKING, Any, Callable
from urllib.parse import parse_qsl, parse_qs, quote_plus, unquote, urlencode, urlparse, urlunparse

from bs4 import BeautifulSoup
import httpx

from .extractors import (
    ExtractedPageData,
    _is_valid_email,
    _normalize_phone,
    extract_certifications,
    extract_from_html,
    extract_prices,
    is_plausible_activity_price,
    is_price_noise_text,
    is_sri_lanka_phone,
    normalize_company_name,
    normalize_currency,
)

if TYPE_CHECKING:
    from .profiles import BusinessProfile


DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

AGGREGATOR_DOMAINS = (
    "tripadvisor.",
    "viator.com",
    "getyourguide.com",
    "gyg.me",
    "klook.com",
    "kkday.com",
    "booking.com",
    "expedia.",
    "agoda.com",
    "hotels.com",
    "trip.com",
    "wanderlog.com",
    "alltrails.com",
    "mindtrip.ai",
    "soultrek.travel",
    "rome2rio.com",
    "lonelyplanet.com",
    "roughguides.com",
    "holidify.com",
    "thrillophilia.com",
    "asiabylocals.com",
    "atlantic.lv",
    "ancorva.com",
    "linktr.ee",
    "wa.me",
    "api.whatsapp.com",
    "g.co",
    "facebook.com",
    "instagram.com",
    "youtube.com",
    "wikipedia.org",
)
EDITORIAL_PATH_SEGMENTS = (
    "/blog/",
    "/blogs/",
    "/inspiration/",
    "/guide/",
    "/guides/",
    "/practical/",
    "/things-to-do/",
    "/article/",
    "/articles/",
    "/compare/",
    "/moments/",
    "/hotel/",
    "/hotels/",
    "/news/",
    "/wiki/",
)
EXCLUDED_DOMAINS = (
    "bestsrilankatours.com",
    "pantheonsite.io",
    "dynamic-media-cdn.tripadvisor.com",
    "shutterstock.com",
    "istockphoto.com",
    "gettyimages.",
    "dreamstime.com",
    "alamy.com",
    "pinterest.",
)
EXCLUDED_URL_PREFIXES = (
    "https://www.google.com/goto",
    "http://www.google.com/goto",
    "https://maps.google.com/maps?client=",
)
EXCLUDED_EXTS = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".pdf", ".mp4")
RELEVANCE_STOPWORDS = {
    "sri",
    "lanka",
    "tour",
    "tours",
    "trip",
    "day",
    "full",
    "half",
    "private",
    "guided",
    "walk",
    "experience",
    "activity",
    "activities",
    "adventure",
    "discovery",
    "discover",
    "special",
    "package",
    "combo",
    "trail",
    "circuit",
    "loop",
    "session",
    "system",
    "town",
    "city",
    "visit",
    "ride",
    "from",
    "and",
    "the",
    "with",
    "for",
}


@dataclass
class SearchConfig:
    """Configuration for API keys and scraping behaviour."""

    google_places_api_key: str = ""
    serper_api_key: str = ""
    gemini_api_key: str = ""
    scrape_websites: bool = True
    request_timeout: float = 12.0
    max_subpages: int = 2
    polite_delay_sec: float = 0.8

    @classmethod
    def from_env(cls) -> "SearchConfig":
        return cls(
            google_places_api_key=os.getenv("GOOGLE_PLACES_API_KEY", "").strip(),
            serper_api_key=os.getenv("SERPER_API_KEY", "").strip(),
            gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
        )


@dataclass
class SupplierOption:
    """A single reliable supplier/operator option found for an activity."""

    name: str = ""
    phone: str = ""
    email: str = ""
    address: str = ""
    website: str = ""
    source_url: str = ""
    public_price: str = ""
    currency: str = ""
    source_type: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "name": self.name,
            "phone": self.phone,
            "email": self.email,
            "address": self.address,
            "website": self.website,
            "source_url": self.source_url,
            "public_price": self.public_price,
            "currency": self.currency,
            "source_type": self.source_type,
        }


@dataclass
class CandidateResult:
    """Normalized candidate returned by a search provider."""

    name: str = ""
    address: str = ""
    phone: str = ""
    email: str = ""
    website: str = ""
    source_url: str = ""
    maps_url: str = ""
    snippet: str = ""
    provider: str = ""
    place_id: str = ""
    extra_urls: list[str] = field(default_factory=list)
    alternatives: list[SupplierOption] = field(default_factory=list)


SOCIAL_MEDIA_DOMAINS: tuple[str, ...] = (
    "facebook.com",
    "instagram.com",
    "youtube.com",
    "youtu.be",
    "tiktok.com",
    "twitter.com",
    "x.com",
    "pinterest.",
    "threads.net",
)
GLOBAL_THIRD_PARTY_LISTING_DOMAINS: tuple[str, ...] = (
    "panjiva.com",
    "volza.com",
    "tradesparq.com",
    "redica.com",
    "seair.co.in",
    "exporthub.com",
    "importgenius.com",
    "zauba.com",
    "dnb.com",
    "kompass.com",
    "europages.",
    "yellowpages.",
    "indiamart.com",
    "tradeindia.com",
    "alibaba.com",
    "globalsources.com",
    "opencorporates.com",
    "zoominfo.com",
    "apollo.io",
    "rocketreach.co",
    "crunchbase.com",
    "bloomberg.com",
    "linkedin.com",
    "glassdoor.",
    "indeed.",
    "yelp.",
    "foursquare.com",
    "mapquest.com",
    "justdial.com",
    "go4worldbusiness.com",
    "globallinker.com",
    "talio.ai",
    "freshdi.com",
    "tendata.com",
    "rainbowpages.lk",
    "ekade.lk",
    "info-clipper.com",
    "indexbox.io",
    "globaltradeplaza.com",
    "globalsuppliersonline.com",
    "marketinsidedata.com",
    "importinfo.com",
    "nbd.ltd",
    "exportgenius.in",
    "trademo.com",
    "trademagellan.com",
    "exportersindia.com",
    "agriexchange.com",
    "tradeimex.in",
    "grapout.com",
    "ubereats.com",
    "srilankatrade.com",
    "lankayp.com",
    "srilankayp.com",
    "google.",
    "goo.gl",
    "booking.com",
    "airbnb.",
    "agoda.com",
    "expedia.",
    "hotels.com",
    "trip.com",
    "vrbo.com",
    "tripadvisor.",
    "viator.com",
    "getyourguide.com",
    "gyg.me",
    "klook.com",
    "kkday.com",
    "mindtrip.ai",
    "wanderlog.com",
    "opentable.",
    "eatapp.co",
    "resy.com",
    "sevenrooms.com",
    "thefork.",
    "zomato.com",
    "swiggy.com",
    "deliveroo.",
    "doordash.com",
    "byobsl.com",
    "reviewguru.lk",
    "ceylonxo.lk",
    "insidekandy.com",
    "ceylonpages.lk",
    "restaurantsinsrilanka.com",
    "kindnessmedia.co",
    "restaurants-us.com",
    "restaurants-world.com",
    "restaurantguru.",
    "sluurpy.",
    "wheree.com",
)
THIRD_PARTY_PATH_PATTERNS: tuple[str, ...] = (
    "/member/",
    "/supplier/",
    "/suppliers/",
    "/buyer/",
    "/buyers/",
    "/seller/",
    "/trader/",
    "/company-profile/",
    "/company-details/",
    "/company/customs-data/",
    "/companies/",
    "/en/company/",
    "/en/shop/",
    "/business/",
    "/vegan-business/",
    "/biz/",
    "/place/details/",
    "/store/",
    "/network/",
    "/sitemap/company/",
    "/directory/",
    "/exporters-directory/",
)
GLOBAL_TRUSTED_DIRECTORY_DOMAINS: tuple[str, ...] = (
    "srilankabusiness.com",
    "edb.gov.lk",
    "dea.gov.lk",
    "sltda.gov.lk",
    "srilankateaboard.lk",
    "srilankanspices.com",
    "ipcnet.org",
)
URL_TYPE_LABELS: dict[str, str] = {
    "official_website": "Official Website",
    "trusted_directory": "Trusted Directory",
    "third_party_listing": "Third-Party Listing",
    "social_media": "Social Media",
    "empty": "",
}


def _is_trusted_directory(url: str, profile: BusinessProfile | None = None) -> bool:
    host = urlparse(url).netloc
    if _host_matches(host, GLOBAL_TRUSTED_DIRECTORY_DOMAINS):
        return True
    if profile is not None and profile.search.trusted_directory_domains:
        return _host_matches(host, profile.search.trusted_directory_domains)
    return False


def classify_url_type(url: str, profile: BusinessProfile | None = None) -> str:
    """Classify any URL across all industries: official website, trusted directory, social media, or third-party listing."""
    clean = str(url or "").strip()
    if not clean:
        return "empty"
    if _is_trusted_directory(clean, profile=profile):
        return "trusted_directory"
    host = urlparse(clean).netloc
    if _host_matches(host, SOCIAL_MEDIA_DOMAINS):
        return "social_media"
    if _host_matches(host, GLOBAL_THIRD_PARTY_LISTING_DOMAINS):
        return "third_party_listing"
    agg_patterns = (
        profile.search.aggregator_domains
        if (profile is not None and profile.search.aggregator_domains)
        else AGGREGATOR_DOMAINS
    )
    if _host_matches(host, agg_patterns):
        return "third_party_listing"
    if _is_editorial_or_directory_url(clean, profile=profile):
        return "third_party_listing"
    path_lower = urlparse(clean).path.lower()
    if not path_lower.endswith("/"):
        path_lower = path_lower + "/"
    if any(seg in path_lower for seg in THIRD_PARTY_PATH_PATTERNS):
        return "third_party_listing"
    return "official_website"


def url_type_label(url_type: str) -> str:
    return URL_TYPE_LABELS.get(url_type, "")


def _host_matches(host: str, patterns: tuple[str, ...]) -> bool:
    clean_host = host.lower().split(":", 1)[0]
    for pat in patterns:
        if pat.endswith("."):
            if clean_host.startswith(pat) or f".{pat}" in clean_host:
                return True
        elif clean_host == pat or clean_host.endswith(f".{pat}"):
            return True
    return False


def _is_aggregator(url: str, profile: BusinessProfile | None = None) -> bool:
    if _is_trusted_directory(url, profile=profile):
        return False
    host = urlparse(url).netloc
    if _host_matches(host, GLOBAL_THIRD_PARTY_LISTING_DOMAINS):
        return True
    patterns = (
        profile.search.aggregator_domains
        if (profile is not None and profile.search.aggregator_domains)
        else AGGREGATOR_DOMAINS
    )
    return _host_matches(host, patterns)


def _is_excluded(url: str, profile: BusinessProfile | None = None) -> bool:
    lowered = url.lower().strip()
    if any(lowered.startswith(prefix) for prefix in EXCLUDED_URL_PREFIXES):
        return True
    parsed = urlparse(lowered)
    if any(parsed.path.endswith(ext) for ext in EXCLUDED_EXTS):
        return True
    patterns = (
        profile.search.excluded_domains
        if (profile is not None and profile.search.excluded_domains)
        else EXCLUDED_DOMAINS
    )
    return _host_matches(parsed.netloc, patterns)


def _build_google_maps_url(title: str, address: str = "", cid: str = "") -> str:
    if cid:
        return f"https://www.google.com/maps?cid={cid}"
    q = " ".join(part for part in (title.strip(), address.strip()) if part).strip()
    if not q:
        return ""
    return f"https://www.google.com/maps/search/?api=1&query={quote_plus(q)}"


GENERIC_PLACE_WORDS = RELEVANCE_STOPWORDS | {
    "cooking",
    "class",
    "safari",
    "whale",
    "watching",
    "diving",
    "surf",
    "surfing",
    "boat",
    "lagoon",
    "beach",
    "temple",
    "park",
    "national",
    "spice",
    "garden",
    "tea",
    "estate",
    "fishing",
    "village",
    "kitchen",
    "hotel",
    "resort",
    "villa",
    "club",
    "center",
    "centre",
}


def _same_business(
    place_name: str,
    url: str,
    title: str,
    profile: BusinessProfile | None = None,
) -> bool:
    """Return True if an organic search result likely belongs to the same business as place_name."""
    if profile is not None:
        generic_words = profile.search.relevance_stopwords | profile.search.generic_place_words
    else:
        generic_words = GENERIC_PLACE_WORDS
    tokens = [
        tok
        for tok in re.split(r"[^a-z0-9]+", place_name.lower())
        if len(tok) >= 3 and tok not in generic_words
    ]
    if not tokens:
        return False
    haystack = f"{_domain_key(url)} {title.lower()}"
    matches = sum(1 for tok in tokens if tok in haystack)
    return matches >= (2 if len(tokens) >= 2 else 1)


AREA_CLUSTERS: dict[str, tuple[str, ...]] = {
    "anuradhapura": ("anuradhapura", "mihintale", "wilpattu", "ritigala", "kalawewa"),
    "arugam bay": ("arugam", "pottuvil", "panama", "kumana", "lahugala", "okanda", "ampara", "gal oya"),
    "bentota": ("bentota", "ahungalla", "beruwala", "kosgoda"),
    "colombo": ("colombo", "mount lavinia", "dehiwala", "negombo", "muthurajawela", "diyatha", "kelaniya"),
    "dambulla": ("dambulla", "sigiriya", "habarana", "kandalama"),
    "ella": ("ella", "badulla", "haputale", "bandarawela", "diyaluma", "lipton", "demodara"),
    "galle": ("galle", "unawatuna", "koggala", "habaraduwa", "thalpe", "ahangama"),
    "hikkaduwa": ("hikkaduwa", "dodanduwa", "galle"),
    "jaffna": ("jaffna", "nallur", "nagadeepa", "delft"),
    "kandy": ("kandy", "peradeniya", "knuckles", "hantane", "ambuluwawa", "gampola", "pinnawala", "matale"),
    "mirissa": ("mirissa", "weligama", "matara", "polhena"),
    "negombo": ("negombo", "katunayake", "muthurajawela", "pamunugama"),
    "nuwara eliya": ("nuwara eliya", "nanu oya", "haputale", "hatton", "ambewela", "horton", "pattipola", "ramboda"),
    "pasikuda": ("pasikuda", "pasikudah", "kalkudah", "batticaloa"),
    "polonnaruwa": ("polonnaruwa", "giritale", "habarana", "minneriya", "kaduruwela", "sigiriya"),
    "sigiriya": ("sigiriya", "dambulla", "habarana", "minneriya", "kaudulla", "pidurangala", "kimbissa", "thalkote", "hiriwadunna", "kayanwala", "kandalama", "kalawewa"),
    "tangalle": ("tangalle", "rekawa", "dikwella", "hiriketiya"),
    "trincomalee": ("trincomalee", "nilaveli", "uppuveli", "pigeon island", "kanniya", "batticaloa"),
    "udawalawe": ("udawalawe", "embilipitiya"),
    "unawatuna": ("unawatuna", "galle", "koggala", "dalawella", "thalpe", "rumassala"),
    "yala": ("yala", "tissamaharama", "kataragama", "kirinda", "bundala", "sithulpawwa"),
}
ALL_SL_PLACE_MARKERS: tuple[str, ...] = tuple(
    sorted(
        {
            loc
            for cluster in AREA_CLUSTERS.values()
            for loc in cluster
        }
        | {"rekawa", "pinnawala", "diyatha", "kalpitiya", "sinharaja", "kitulgala", "adams peak"},
        key=len,
        reverse=True,
    )
)


def _place_matches_area(
    title: str,
    address: str,
    area: str,
    activity_name: str = "",
    profile: BusinessProfile | None = None,
) -> bool:
    """Reject Places results explicitly located in a different city/district when clusters are configured."""
    if not area or not area.strip():
        return True
    if profile is not None:
        clusters = profile.search.area_clusters
        if not clusters:
            return True
        all_markers = tuple(
            sorted({loc for cluster in clusters.values() for loc in cluster}, key=len, reverse=True)
        )
    else:
        clusters = AREA_CLUSTERS
        all_markers = ALL_SL_PLACE_MARKERS

    area_key = area.strip().lower()
    allowed = set(clusters.get(area_key, (area_key,)))
    if activity_name:
        act_lower = activity_name.lower()
        for marker in all_markers:
            if marker in act_lower:
                allowed.add(marker)

    text = f"{title} {address}".lower()
    for marker in all_markers:
        if marker in allowed:
            continue
        if re.search(rf"(?<![a-z]){re.escape(marker)}(?![a-z])", text):
            if not any(re.search(rf"(?<![a-z]){re.escape(ok)}(?![a-z])", text) for ok in allowed):
                return False
    return True


def _extract_whatsapp_phone(url: str) -> str:
    m = re.search(r"(?:wa\.me/|phone=)(\+?\d{9,15})", url, flags=re.IGNORECASE)
    if not m:
        return ""
    return _normalize_phone(m.group(1))


def _is_editorial_or_directory_url(url: str, profile: BusinessProfile | None = None) -> bool:
    if _is_trusted_directory(url, profile=profile):
        return False
    path = urlparse(url).path.lower()
    if not path.endswith("/"):
        path = path + "/"
    segments = (
        profile.search.editorial_path_segments
        if (profile is not None and profile.search.editorial_path_segments)
        else EDITORIAL_PATH_SEGMENTS
    )
    return any(seg in path for seg in segments)


def _clean_place_address(address: str) -> str:
    cleaned = address.strip()
    if not cleaned:
        return ""
    if cleaned.startswith(('"', "'", "“", "‘")):
        return ""
    return cleaned


def _is_relevant_organic(
    title: str,
    snippet: str,
    url: str,
    activity_name: str,
    area: str,
    profile: BusinessProfile | None = None,
) -> bool:
    """Check whether an organic search result is genuinely relevant to the query and optional area."""
    if _is_editorial_or_directory_url(url, profile=profile):
        return False

    stopwords = (
        profile.search.relevance_stopwords
        if (profile is not None and profile.search.relevance_stopwords)
        else RELEVANCE_STOPWORDS
    )
    parsed = urlparse(url)
    title_and_url = f"{title} {parsed.netloc} {parsed.path}".lower()
    full_haystack = f"{title_and_url} {snippet.lower()}"

    area_tokens = [
        tok for tok in re.split(r"[^a-z0-9]+", (area or "").lower()) if len(tok) >= 3 and tok not in stopwords
    ]
    if area_tokens and not any(tok in full_haystack for tok in area_tokens):
        return False

    activity_tokens = [
        tok
        for tok in re.split(r"[^a-z0-9]+", activity_name.lower())
        if len(tok) >= 3 and tok not in stopwords and tok not in area_tokens
    ]
    if not activity_tokens:
        return True
    return any(tok in title_and_url for tok in activity_tokens)


def _merge_extracted(base: ExtractedPageData, incoming: ExtractedPageData) -> ExtractedPageData:
    if not base.name and incoming.name:
        base.name = incoming.name
    for item in incoming.emails:
        if item not in base.emails:
            base.emails.append(item)
    for item in incoming.phones:
        if item not in base.phones:
            base.phones.append(item)
    for item in incoming.addresses:
        if item not in base.addresses:
            base.addresses.append(item)
    for item in incoming.prices:
        if item not in base.prices:
            base.prices.append(item)
    for k, v in incoming.custom_fields.items():
        if v and not base.custom_fields.get(k):
            base.custom_fields[k] = v
    return base


DIRECTORY_OPERATOR_EMAIL_DOMAINS: tuple[str, ...] = (
    "edb.gov.lk",
    "srilankabusiness.com",
    "dea.gov.lk",
    "srilankanspices.com",
    "ipcnet.org",
    "srilankaexport.com",
    "ibpdbureau.com",
    "sltda.gov.lk",
    "insidekandy.com",
    "ceylonxo.lk",
    "reviewguru.lk",
    "byobsl.com",
    "ceylonpages.lk",
)
FREE_EMAIL_DOMAINS: frozenset[str] = frozenset(
    {
        "gmail.com",
        "googlemail.com",
        "yahoo.com",
        "ymail.com",
        "hotmail.com",
        "outlook.com",
        "live.com",
        "icloud.com",
        "aol.com",
        "protonmail.com",
        "proton.me",
    }
)


def _is_portal_or_directory_email(email: str, profile: BusinessProfile | None = None) -> bool:
    """Return True if an email belongs to a known directory, aggregator, or listing portal operator."""
    clean = str(email or "").strip().lower()
    if "@" not in clean:
        return True
    dom = clean.rsplit("@", 1)[-1]
    if _host_matches(dom, DIRECTORY_OPERATOR_EMAIL_DOMAINS):
        return True
    if _host_matches(dom, GLOBAL_THIRD_PARTY_LISTING_DOMAINS):
        return True
    if _host_matches(dom, SOCIAL_MEDIA_DOMAINS):
        return True
    if profile is not None and profile.search.trusted_directory_domains:
        if _host_matches(dom, profile.search.trusted_directory_domains):
            return True
    return False


def _email_brand_tokens(text: str, profile: BusinessProfile | None = None) -> set[str]:
    stopwords = (
        (profile.search.relevance_stopwords | profile.search.generic_place_words)
        if profile is not None
        else GENERIC_PLACE_WORDS
    )
    return {
        tok
        for tok in re.split(r"[^a-z0-9]+", (text or "").lower())
        if len(tok) >= 4 and tok not in stopwords
    }


def _is_email_plausible_for_business(
    email: str,
    website: str,
    business_name: str,
    *,
    profile: BusinessProfile | None = None,
    from_official_site: bool = False,
) -> bool:
    """Reject directory/portal emails always, and reject unrelated snippet/AI emails when not from the official site."""
    clean = str(email or "").strip().lower()
    if not clean or "@" not in clean or not _is_valid_email(clean):
        return False
    if _is_portal_or_directory_email(clean, profile=profile):
        return False
    if from_official_site:
        return True

    local_part, em_dom = clean.rsplit("@", 1)
    site_dom = _domain_key(website) if website else ""
    if site_dom and (em_dom == site_dom or em_dom.endswith(f".{site_dom}") or site_dom.endswith(f".{em_dom}")):
        return True

    # Build brand tokens from business name and official website root label
    brand_tokens = _email_brand_tokens(business_name, profile=profile)
    if site_dom:
        site_root = site_dom.split(".", 1)[0]
        if len(site_root) >= 4:
            brand_tokens.add(site_root)
            brand_tokens.update(_email_brand_tokens(site_root, profile=profile))

    # If we have no brand tokens to check against, be conservative only when email is foreign to an official website
    if not brand_tokens:
        return not bool(site_dom)

    em_compact = re.sub(r"[^a-z0-9]+", "", f"{local_part}{em_dom.split('.', 1)[0]}")
    for tok in brand_tokens:
        if tok in em_compact:
            return True
    # Allow free email providers only if the local part contains at least one brand token (checked above)
    if em_dom in FREE_EMAIL_DOMAINS:
        return False
    return False


class WebsiteScraper:
    """Fetches a candidate website and its key subpages to extract contacts & prices."""

    def __init__(self, timeout: float = 12.0, max_subpages: int = 2) -> None:
        self.timeout = timeout
        self.max_subpages = max_subpages

    def scrape(
        self,
        url: str,
        client: httpx.Client,
        profile: BusinessProfile | None = None,
    ) -> tuple[ExtractedPageData, str]:
        aggregated = ExtractedPageData()
        raw_text_chunks: list[str] = []
        visited: set[str] = set()
        is_root_directory = _is_trusted_directory(url, profile=profile)

        def _fetch_one(target_url: str) -> tuple[ExtractedPageData | None, list[str]]:
            norm = target_url.rstrip("/")
            if norm in visited:
                return None, []
            visited.add(norm)
            is_dir = _is_trusted_directory(target_url, profile=profile)
            try:
                resp = client.get(target_url, timeout=self.timeout, follow_redirects=True)
                if resp.status_code >= 400 or "text/html" not in resp.headers.get("content-type", ""):
                    return None, []
                html = resp.text[:400_000]
                dir_blocked = DIRECTORY_OPERATOR_EMAIL_DOMAINS if is_dir else ()
                extracted, links = extract_from_html(
                    str(resp.url),
                    html,
                    profile=profile,
                    is_directory=is_dir,
                    exclude_email_domains=dir_blocked,
                )
                soup = BeautifulSoup(html, "html.parser")
                for tag in soup(["script", "style", "noscript", "svg"]):
                    tag.decompose()
                if is_dir:
                    for chrome in soup(["header", "footer", "nav", "aside"]):
                        chrome.decompose()
                    main_node = soup.find("main") or soup.find("article")
                    if main_node is not None and len(main_node.get_text(" ", strip=True)) >= 100:
                        soup = main_node
                raw_text_chunks.append(soup.get_text(" ", strip=True)[:6000])
                return extracted, links
            except httpx.HTTPError:
                return None, []

        first_data, sub_links = _fetch_one(url)
        if first_data:
            _merge_extracted(aggregated, first_data)

        if not is_root_directory:
            for link in sub_links[: self.max_subpages]:
                sub_data, _ = _fetch_one(link)
                if sub_data:
                    _merge_extracted(aggregated, sub_data)

            # If an official website URL pointed to a subpage (e.g. /category/uncategorized/ or /sample-page/)
            # and still lacks a phone or email, check the domain's root homepage and its contact subpage.
            parsed_url = urlparse(url)
            if (
                self.max_subpages > 0
                and parsed_url.scheme in ("http", "https")
                and parsed_url.netloc
                and parsed_url.path.strip("/")
                and (not aggregated.phones or not aggregated.emails)
                and classify_url_type(url, profile=profile) == "official_website"
            ):
                root_url = f"{parsed_url.scheme}://{parsed_url.netloc}/"
                if root_url.rstrip("/") not in visited:
                    root_data, root_links = _fetch_one(root_url)
                    if root_data:
                        _merge_extracted(aggregated, root_data)
                    if not aggregated.phones or not aggregated.emails:
                        for link in root_links[:1]:
                            sub_data, _ = _fetch_one(link)
                            if sub_data:
                                _merge_extracted(aggregated, sub_data)

        return aggregated, "\n".join(raw_text_chunks)


def _domain_key(url: str) -> str:
    return urlparse(url).netloc.lower().removeprefix("www.")


def _dedupe_options(options: list[SupplierOption], primary_name: str = "", primary_site: str = "") -> list[SupplierOption]:
    """Keep reliable, non-duplicate supplier options."""
    seen_domains: set[str] = set()
    seen_names: set[str] = set()
    if primary_site:
        seen_domains.add(_domain_key(primary_site))
    if primary_name:
        seen_names.add(re.sub(r"[^a-z0-9]+", "", primary_name.lower()))

    seen_source_urls: set[str] = set()
    cleaned: list[SupplierOption] = []
    for opt in options:
        if not opt.name and not opt.website:
            continue
        has_actionable = bool(opt.phone or opt.email or opt.website or opt.source_url)
        if not has_actionable:
            continue
        dom = _domain_key(opt.website) if opt.website else ""
        src_url_norm = opt.source_url.rstrip("/").lower() if opt.source_url else ""
        name_key = re.sub(r"[^a-z0-9]+", "", opt.name.lower()) if opt.name else ""
        if opt.source_type in ("Trusted Directory", "Third-Party Listing") and src_url_norm:
            if src_url_norm in seen_source_urls:
                continue
            seen_source_urls.add(src_url_norm)
            cleaned.append(opt)
            continue
        if dom and dom in seen_domains:
            continue
        if name_key and name_key in seen_names:
            continue
        if dom:
            seen_domains.add(dom)
        if name_key:
            seen_names.add(name_key)
        cleaned.append(opt)
    return cleaned


def search_google_places(
    query: str,
    api_key: str,
    client: httpx.Client,
    timeout: float = 12.0,
    activity_name: str = "",
    area: str = "",
    profile: BusinessProfile | None = None,
) -> CandidateResult | None:
    """Query Google Places API (New) Text Search."""
    endpoint = "https://places.googleapis.com/v1/places:searchText"
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": api_key,
        "X-Goog-FieldMask": (
            "places.id,places.displayName,places.formattedAddress,"
            "places.internationalPhoneNumber,places.nationalPhoneNumber,"
            "places.websiteUri,places.googleMapsUri"
        ),
    }
    resp = client.post(endpoint, headers=headers, json={"textQuery": query, "maxResultCount": 5}, timeout=timeout)
    resp.raise_for_status()
    places = resp.json().get("places", [])
    if not places:
        return None

    primary: CandidateResult | None = None
    alts: list[SupplierOption] = []
    for place in places:
        site_uri = place.get("websiteUri", "")
        if site_uri and _is_excluded(site_uri, profile=profile):
            continue
        display_name = (place.get("displayName") or {}).get("text", "")
        address = _clean_place_address(place.get("formattedAddress", ""))
        if not _place_matches_area(display_name, address, area, activity_name, profile=profile):
            continue
        phone = place.get("internationalPhoneNumber") or place.get("nationalPhoneNumber") or ""
        maps_uri = place.get("googleMapsUri", "") or _build_google_maps_url(display_name, address)
        place_id = str(place.get("id") or "").strip()
        clean_site = "" if (site_uri and _is_aggregator(site_uri, profile=profile)) else site_uri
        if primary is None:
            primary = CandidateResult(
                name=display_name,
                address=address,
                phone=phone,
                website=clean_site,
                source_url=site_uri or maps_uri,
                maps_url=maps_uri,
                provider="Google Places API",
                place_id=place_id,
            )
        else:
            alts.append(
                SupplierOption(
                    name=display_name,
                    phone=phone,
                    address=address,
                    website=clean_site,
                    source_url=site_uri or maps_uri,
                    source_type="Google Places",
                )
            )
    if primary is not None:
        primary.alternatives = _dedupe_options(alts, primary.name, primary.website)
    return primary


def search_serper(
    query: str,
    api_key: str,
    client: httpx.Client,
    timeout: float = 12.0,
    activity_name: str = "",
    area: str = "",
    profile: BusinessProfile | None = None,
    include_places: bool = True,
    include_search: bool = True,
) -> CandidateResult | None:
    """Query Serper.dev Places and/or Organic Search, collecting reliable supplier options."""
    headers = {"X-API-KEY": api_key, "Content-Type": "application/json"}
    gl = profile.country_code if profile is not None else "lk"
    hl = profile.language if profile is not None else "en"
    payload = {"q": query, "gl": gl, "hl": hl}

    result = CandidateResult(provider="Serper.dev")
    alts: list[SupplierOption] = []

    # 1. Optional Places endpoint for verified phone/address/website
    if include_places:
        try:
            places_resp = client.post("https://google.serper.dev/places", headers=headers, json=payload, timeout=timeout)
            if places_resp.status_code in (401, 402, 429):
                places_resp.raise_for_status()
            if places_resp.status_code == 200:
                places = places_resp.json().get("places", [])
                for p in places:
                    p_site = p.get("website", "")
                    if p_site and _is_excluded(p_site, profile=profile):
                        continue
                    p_title = p.get("title", "")
                    p_addr = _clean_place_address(p.get("address", ""))
                    if not _place_matches_area(p_title, p_addr, area, activity_name, profile=profile):
                        continue
                    p_phone = p.get("phoneNumber", "") or _extract_whatsapp_phone(p_site)
                    p_cid = str(p.get("cid") or "").strip()
                    p_maps = _build_google_maps_url(p_title, p_addr, cid=p_cid)
                    clean_p_site = "" if (p_site and _is_aggregator(p_site, profile=profile)) else p_site

                    if not result.name and not result.phone and not result.website:
                        result.name = p_title
                        result.address = p_addr
                        result.phone = p_phone
                        result.website = clean_p_site
                        result.maps_url = p_maps
                        result.source_url = p_site or p_maps
                    else:
                        alts.append(
                            SupplierOption(
                                name=p_title,
                                phone=p_phone,
                                address=p_addr,
                                website=clean_p_site,
                                source_url=p_site or p_maps,
                                source_type="Google Maps / Places",
                            )
                        )
        except httpx.HTTPStatusError:
            raise
        except httpx.HTTPError:
            pass

    # 2. Organic Search for additional reliable websites, fallback social/directory links, and snippets
    organic: list[dict[str, Any]] = []
    if include_search:
        search_resp = client.post("https://google.serper.dev/search", headers=headers, json=payload, timeout=timeout)
        search_resp.raise_for_status()
        organic = search_resp.json().get("organic", [])

    had_places_match = bool(result.name or result.phone or result.website)
    snippets: list[str] = []
    official_company_urls: list[str] = []
    trusted_dir_urls: list[str] = []
    social_matched_urls: list[str] = []
    third_party_urls: list[str] = []

    for item in organic[:10]:
        link = _clean_tracking_params(item.get("link", ""))
        title = item.get("title", "")
        snippet = item.get("snippet", "")
        if link and _is_excluded(link, profile=profile):
            continue
        if snippet:
            snippets.append(f"{title}: {snippet}")
        if not link:
            continue

        clean_title = title.split("|")[0].split("-")[0].strip()
        u_type = classify_url_type(link, profile=profile)
        is_relevant = _is_relevant_organic(title, snippet, link, activity_name, area, profile=profile)
        same_biz = _same_business(activity_name or result.name, link, title, profile=profile)

        if u_type == "social_media":
            # Avoid unrelated social/YouTube channels (e.g. @CeylonAgri for Agricylon)
            if same_biz or (had_places_match and _same_business(result.name, link, title, profile=profile)):
                social_matched_urls.append(link)
            continue

        if u_type == "third_party_listing":
            third_party_urls.append(link)
            if is_relevant:
                alts.append(
                    SupplierOption(
                        name=clean_title or _domain_key(link),
                        website="",
                        source_url=link,
                        source_type="Third-Party Listing",
                    )
                )
            continue

        if u_type == "trusted_directory":
            if is_relevant or same_biz:
                trusted_dir_urls.append(link)
                if not result.name and clean_title:
                    result.name = clean_title
                alts.append(
                    SupplierOption(
                        name=clean_title or _domain_key(link),
                        website="",
                        source_url=link,
                        source_type="Trusted Directory",
                    )
                )
            continue

        # official_website
        if not result.website and had_places_match and _same_business(result.name, link, title, profile=profile):
            result.website = link
            official_company_urls.insert(0, link)
            continue
        if is_relevant:
            if same_biz:
                official_company_urls.insert(0, link)
            else:
                official_company_urls.append(link)
            if not result.name and clean_title:
                result.name = clean_title
            item_prices = extract_prices(snippet, max_items=1, profile=profile) if snippet else []
            alts.append(
                SupplierOption(
                    name=clean_title or _domain_key(link),
                    website=link,
                    source_url=link,
                    public_price=item_prices[0][0] if item_prices else "",
                    currency=item_prices[0][1] if item_prices else "",
                    source_type="Official Website",
                )
            )

    # Always prioritize an official company-owned website over directories/third-party listings
    if not result.website and not had_places_match and official_company_urls:
        result.website = official_company_urls[0]
    elif result.website and classify_url_type(result.website, profile=profile) != "official_website" and official_company_urls:
        result.website = official_company_urls[0]

    fallback_urls = trusted_dir_urls + social_matched_urls + third_party_urls
    if not result.source_url or result.source_url == result.maps_url:
        result.source_url = result.website or (fallback_urls[0] if fallback_urls else "") or result.maps_url
    result.extra_urls = official_company_urls + trusted_dir_urls[:2] + fallback_urls[:3]
    result.snippet = "\n".join(snippets)
    result.alternatives = _dedupe_options(alts, result.name, result.website)

    if not (result.name or result.website or result.snippet):
        return None
    return result


def _decode_ddg_link(href: str) -> str:
    if "uddg=" in href:
        parsed = urlparse(href)
        qs = parse_qs(parsed.query)
        if "uddg" in qs and qs["uddg"]:
            return unquote(qs["uddg"][0])
    if href.startswith("//"):
        return "https:" + href
    return href


def search_duckduckgo_html(
    query: str,
    client: httpx.Client,
    timeout: float = 12.0,
    activity_name: str = "",
    area: str = "",
    profile: BusinessProfile | None = None,
) -> CandidateResult | None:
    """Free search using DuckDuckGo HTML endpoint (no API key required)."""
    resp = client.post(
        "https://html.duckduckgo.com/html/",
        data={"q": query, "kl": "wt-wt"},
        timeout=timeout,
        follow_redirects=True,
    )
    if resp.status_code in (202, 403, 429):
        return None
    resp.raise_for_status()

    soup = BeautifulSoup(resp.text, "html.parser")
    official_company_urls: list[str] = []
    trusted_dir_urls: list[str] = []
    social_matched_urls: list[str] = []
    third_party_urls: list[str] = []
    snippets: list[str] = []
    best_title = ""
    alts: list[SupplierOption] = []

    for block in soup.select(".result, .web-result"):
        a_tag = block.select_one("a.result__a, a.result-link")
        if not a_tag or not a_tag.get("href"):
            continue
        link = _clean_tracking_params(_decode_ddg_link(str(a_tag["href"])))
        if not link.startswith("http") or _is_excluded(link, profile=profile):
            continue
        title = a_tag.get_text(" ", strip=True)
        snip_tag = block.select_one(".result__snippet, .result-snippet")
        snip = snip_tag.get_text(" ", strip=True) if snip_tag else ""
        if snip:
            snippets.append(f"{title}: {snip}")

        clean_title = title.split("|")[0].split("-")[0].strip()
        u_type = classify_url_type(link, profile=profile)
        is_relevant = _is_relevant_organic(title, snip, link, activity_name, area, profile=profile)
        same_biz = _same_business(activity_name, link, title, profile=profile)

        if u_type == "social_media":
            if same_biz:
                social_matched_urls.append(link)
            continue
        if u_type == "third_party_listing":
            third_party_urls.append(link)
            continue
        if u_type == "trusted_directory":
            if is_relevant or same_biz:
                trusted_dir_urls.append(link)
                if not best_title:
                    best_title = clean_title
                alts.append(
                    SupplierOption(
                        name=clean_title or _domain_key(link),
                        website="",
                        source_url=link,
                        source_type="Trusted Directory",
                    )
                )
            continue
        if is_relevant:
            if same_biz:
                official_company_urls.insert(0, link)
            else:
                official_company_urls.append(link)
            if not best_title:
                best_title = clean_title
            item_prices = extract_prices(snip, max_items=1, profile=profile) if snip else []
            alts.append(
                SupplierOption(
                    name=clean_title or _domain_key(link),
                    website=link,
                    source_url=link,
                    public_price=item_prices[0][0] if item_prices else "",
                    currency=item_prices[0][1] if item_prices else "",
                    source_type="Official Website",
                )
            )
        else:
            third_party_urls.append(link)

    fallback_urls = trusted_dir_urls + social_matched_urls + third_party_urls
    if not official_company_urls and not fallback_urls:
        return None

    website = official_company_urls[0] if official_company_urls else ""
    source_url = website or fallback_urls[0]
    if not best_title and snippets:
        best_title = snippets[0].split(":")[0].strip()

    return CandidateResult(
        name=best_title,
        website=website,
        source_url=source_url,
        snippet="\n".join(snippets[:6]),
        provider="DuckDuckGo Free Search",
        extra_urls=official_company_urls + trusted_dir_urls[:2] + fallback_urls[:3],
        alternatives=_dedupe_options(alts, best_title, website),
    )


def search_nominatim(
    query: str,
    client: httpx.Client,
    timeout: float = 10.0,
    profile: BusinessProfile | None = None,
) -> CandidateResult | None:
    """Fallback place lookup via OpenStreetMap Nominatim."""
    headers = {"User-Agent": "MultiBusinessDataFinder/1.0 (local-app)"}
    params: dict[str, Any] = {
        "q": query,
        "format": "jsonv2",
        "addressdetails": 1,
        "extratags": 1,
        "limit": 2,
    }
    country_code = profile.country_code if profile is not None else "lk"
    if country_code:
        params["countrycodes"] = country_code
    resp = client.get("https://nominatim.openstreetmap.org/search", headers=headers, params=params, timeout=timeout)
    if resp.status_code != 200:
        return None
    items = resp.json()
    if not items:
        return None
    top = items[0]
    extratags = top.get("extratags") or {}
    return CandidateResult(
        name=top.get("name") or top.get("display_name", "").split(",")[0],
        address=top.get("display_name", ""),
        phone=extratags.get("phone") or extratags.get("contact:phone") or "",
        email=extratags.get("email") or extratags.get("contact:email") or "",
        website=extratags.get("website") or extratags.get("contact:website") or "",
        source_url=f"https://www.openstreetmap.org/{top.get('osm_type', 'node')}/{top.get('osm_id', '')}",
        provider="OpenStreetMap Nominatim",
    )


def verify_gemini_grounding(
    ai_data: dict[str, Any],
    source_text: str,
    profile: BusinessProfile | None = None,
    *,
    blocked_email_domains: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Verify that Gemini-extracted fields actually appear in source_text to prevent hallucinations."""
    text_lower = source_text.lower()
    text_no_commas = re.sub(r",(?=\d{3}\b)", "", text_lower)
    text_digits = re.sub(r"\D", "", source_text)
    sri_lanka_only = profile.phone_country_only if profile is not None else True

    verified: dict[str, Any] = {
        "matched_name": "",
        "email": "",
        "phone": "",
        "address": "",
        "public_price": "",
        "currency": "",
        "price_notes": "",
        "custom_fields": {},
    }

    name = str(ai_data.get("matched_name") or "").strip()
    if name:
        name_tokens = [tok for tok in re.split(r"[^a-z0-9]+", name.lower()) if len(tok) >= 3]
        if name.lower() in text_lower or (name_tokens and any(tok in text_lower for tok in name_tokens)):
            verified["matched_name"] = name

    email = str(ai_data.get("email") or "").strip().lower()
    if email and _is_valid_email(email) and email in text_lower:
        em_dom = email.rsplit("@", 1)[-1]
        is_blocked_dom = any(
            em_dom == p.lower().removeprefix("www.") or em_dom.endswith(f".{p.lower().removeprefix('www.')}")
            for p in blocked_email_domains
        )
        if not is_blocked_dom:
            verified["email"] = email

    raw_phone = str(ai_data.get("phone") or "").strip()
    if raw_phone:
        # Handle multi-phone strings returned by AI like "+94 (0)11 2385917, (0)11 2385918"
        parts = [p.strip() for p in re.split(r"[,;/]+", raw_phone) if p.strip()]
        clean_phones: list[str] = []
        for part in parts:
            cand_raw = part
            if cand_raw.startswith("(0)") and raw_phone.strip().startswith("+94"):
                cand_raw = "+94" + cand_raw[3:]
            norm_phone = _normalize_phone(cand_raw)
            phone_digits = re.sub(r"\D", "", norm_phone or cand_raw)
            phone_ok = (not sri_lanka_only) or is_sri_lanka_phone(norm_phone or cand_raw)
            if len(phone_digits) >= 9 and phone_digits[-9:] in text_digits and phone_ok:
                val = norm_phone or cand_raw
                if val not in clean_phones:
                    clean_phones.append(val)
        if clean_phones:
            verified["phone"] = "; ".join(clean_phones[:2])

    address = str(ai_data.get("address") or "").strip()
    if address:
        addr_tokens = [tok for tok in re.split(r"[^a-z0-9]+", address.lower()) if len(tok) >= 4]
        if addr_tokens and sum(1 for tok in addr_tokens if tok in text_lower) >= max(1, len(addr_tokens) // 2):
            verified["address"] = address

    raw_price = str(ai_data.get("public_price") or "").strip()
    raw_curr = str(ai_data.get("currency") or "").strip()
    price_notes_raw = str(ai_data.get("price_notes") or "").strip()
    norm_curr = normalize_currency(raw_curr, price_notes_raw or source_text)
    allow_price = True if profile is None else profile.extraction.extract_prices
    if allow_price and raw_price and not is_price_noise_text(price_notes_raw, profile=profile):
        num_match = re.search(r"\d[\d,]*(?:\.\d+)?", raw_price)
        if num_match:
            clean_num = num_match.group(0).replace(",", "")
            try:
                num_val = float(clean_num)
            except ValueError:
                num_val = 0.0
            num_pat = re.compile(rf"(?<!\d){re.escape(clean_num)}(?!\d)")
            num_hit = num_pat.search(text_no_commas)
            if not num_hit and clean_num.endswith(".00"):
                num_hit = re.search(rf"(?<!\d){re.escape(clean_num.split('.')[0])}(?!\d)", text_no_commas)
            if num_hit:
                ctx_slice = text_no_commas[max(0, num_hit.start() - 60) : min(len(text_no_commas), num_hit.end() + 70)]
                if not is_price_noise_text(ctx_slice, profile=profile) and is_plausible_activity_price(
                    num_val, norm_curr, f"{price_notes_raw} {ctx_slice}", profile=profile
                ):
                    verified["public_price"] = clean_num
                    verified["currency"] = norm_curr
                    verified["price_notes"] = price_notes_raw

    # Ground custom profile fields against source_text as well
    if profile is not None:
        custom_out: dict[str, str] = {}
        for cf in profile.extraction.custom_fields:
            raw_field = ai_data.get(cf.key)
            if isinstance(raw_field, list):
                raw_val = ", ".join(str(x).strip() for x in raw_field if str(x).strip())
            else:
                raw_val = str(raw_field or "").strip()
            if not raw_val:
                continue
            tokens = [tok for tok in re.split(r"[^a-z0-9]+", raw_val.lower()) if len(tok) >= 3]
            if raw_val.lower() in text_lower or (tokens and any(tok in text_lower for tok in tokens)):
                custom_out[cf.key] = raw_val
        verified["custom_fields"] = custom_out

    return verified


def extract_with_gemini(
    activity_name: str,
    area: str,
    scraped_text: str,
    api_key: str,
    client: httpx.Client,
    timeout: float = 10.0,
    profile: BusinessProfile | None = None,
    *,
    blocked_email_domains: tuple[str, ...] = (),
) -> dict[str, Any] | None:
    """Optional Gemini Flash extraction for messy scraped website/snippet text."""
    if not api_key or not scraped_text.strip():
        return None
    context_text = scraped_text[:10000]
    if profile is not None and profile.extraction.gemini_prompt_template:
        prompt = profile.extraction.gemini_prompt_template.format(
            country=profile.country_name,
            query=activity_name,
            location=area or profile.country_name,
            context_text=context_text,
        )
    else:
        prompt = (
            f"Extract ONLY publicly stated facts from the text below for the Sri Lanka activity "
            f"'{activity_name}' in '{area}'. Do NOT invent or guess any email, phone, address, or price.\n"
            f"Return strict JSON with keys: matched_name, email, phone, address, public_price, currency, price_notes.\n"
            f"Use empty string '' for any field not clearly present in the text.\n\n"
            f"TEXT:\n{context_text}"
        )
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.0},
    }
    for model_id in ("gemini-flash-lite-latest", "gemini-flash-latest"):
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_id}:generateContent?key={api_key}"
        try:
            resp = client.post(url, json=payload, timeout=timeout)
            if resp.status_code in (429, 503):
                continue
            if resp.status_code != 200:
                return None
            candidates = resp.json().get("candidates", [])
            if not candidates:
                return None
            text_out = candidates[0]["content"]["parts"][0]["text"]
            data = json.loads(text_out)
            return (
                verify_gemini_grounding(
                    data,
                    context_text,
                    profile=profile,
                    blocked_email_domains=blocked_email_domains,
                )
                if isinstance(data, dict)
                else None
            )
        except (httpx.HTTPError, KeyError, IndexError, json.JSONDecodeError):
            continue
    return None


TRACKING_QUERY_PARAMS = frozenset({"srsltid", "fbclid", "gclid", "mc_cid", "mc_eid"})


def _clean_tracking_params(url: str) -> str:
    """Remove Google/ad tracking parameters such as srsltid or utm_* from URLs."""
    raw = str(url or "").strip()
    if not raw or "?" not in raw:
        return raw
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https"):
        return raw
    kept = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if k.lower() not in TRACKING_QUERY_PARAMS and not k.lower().startswith("utm_")
    ]
    return urlunparse(parsed._replace(query=urlencode(kept, doseq=True)))


def _extract_status_code(exc: Exception) -> int | None:
    if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None:
        return exc.response.status_code
    return None


def _default_strategy(config: SearchConfig, profile: BusinessProfile | None) -> str:
    if profile is not None:
        return profile.default_strategy
    if config.google_places_api_key:
        return "google_places_first"
    if config.serper_api_key:
        return "serper_first"
    return "free_only"


def _scrape_with_domain_cache(
    scraper: WebsiteScraper,
    url: str,
    client: httpx.Client,
    profile: BusinessProfile | None,
    domain_cache_get: Callable[[str], dict[str, Any] | None] | None,
    domain_cache_set: Callable[[str, dict[str, Any]], None] | None,
    budget_controller: Any | None,
) -> tuple[ExtractedPageData, str]:
    dom = _domain_key(url)
    # Never share domain-level cache for multi-company directories or aggregators
    use_dom_cache = bool(
        dom
        and not _is_trusted_directory(url, profile=profile)
        and not _is_aggregator(url, profile=profile)
    )
    if use_dom_cache and domain_cache_get is not None:
        cached = domain_cache_get(dom)
        if cached is not None:
            if budget_controller is not None:
                budget_controller.record_call("website_scrape", "fetch", status_code=200, cache_hit=True, note=dom)
            return (
                ExtractedPageData(
                    name=cached.get("name", ""),
                    emails=list(cached.get("emails") or []),
                    phones=list(cached.get("phones") or []),
                    addresses=list(cached.get("addresses") or []),
                    prices=[tuple(p) for p in (cached.get("prices") or [])],
                    custom_fields=dict(cached.get("custom_fields") or {}),
                ),
                str(cached.get("raw_text") or ""),
            )

    data, raw_text = scraper.scrape(url, client, profile=profile)
    if budget_controller is not None:
        budget_controller.record_call("website_scrape", "fetch", status_code=200, cache_hit=False, note=dom)
    if use_dom_cache and domain_cache_set is not None and (data.emails or data.phones or data.addresses or data.prices or data.custom_fields):
        domain_cache_set(
            dom,
            {
                "name": data.name,
                "emails": data.emails,
                "phones": data.phones,
                "addresses": data.addresses,
                "prices": [list(p) for p in data.prices],
                "custom_fields": data.custom_fields,
                "raw_text": raw_text[:6000],
            },
        )
    return data, raw_text


def _price_matches_query_context(query_name: str, price_notes: str, *, allow_mismatch: bool = False) -> bool:
    """Reject obvious duration/service-unit mismatches between the requested item and a price snippet."""
    if allow_mismatch or not query_name or not price_notes:
        return True
    q = query_name.lower()
    p = price_notes.lower()

    wants_full_day = bool(re.search(r"\bfull[\s\-]?day\b", q))
    wants_half_day = bool(re.search(r"\bhalf[\s\-]?day\b", q))
    wants_night = bool(re.search(r"\b(?:night|overnight|evening|sunset|dawn)\b", q))

    # Full-day request should not accept short hourly/ticket-only prices (e.g. "3 h Ticket $8")
    if wants_full_day and re.search(r"\b(?:[1-3]\s*(?:h|hr|hrs|hours?)\s*(?:ticket|tour)?|entry\s+ticket|per\s+hour|hourly)\b", p):
        return False
    # Day/half-day request should not silently use a "night safari" or "overnight" rate
    if (wants_full_day or wants_half_day) and not wants_night and re.search(r"\b(?:night\s+safari|overnight)\b", p):
        return False
    # Generic request without "night" should not attach a "night safari" price
    if not wants_night and re.search(r"\bnight\s+safari\b", p):
        return False
    return True


def _pick_best_price(
    website_prices: list[tuple[str, str, str]],
    snippet_prices: list[tuple[str, str, str]],
    activity_name: str,
    *,
    website_url_type: str,
) -> tuple[str, str, str, str]:
    """Select the best valid price while tracking its true source (no silent snippet mixing).

    Returns (amount, currency, notes, price_source).
    """
    site_src = website_url_type if website_url_type in ("official_website", "trusted_directory", "third_party_listing") else "official_website"
    for amt, curr, note in website_prices:
        if _price_matches_query_context(activity_name, note):
            return amt, curr, note, site_src
    for amt, curr, note in snippet_prices:
        if _price_matches_query_context(activity_name, note):
            tagged = note if note.startswith("[Reference snippet]") else f"[Reference snippet] {note}"
            return amt, curr, tagged, "search_snippet"
    return "", "", "", ""


def run_single_lookup(
    query: str,
    activity_name: str,
    area: str,
    config: SearchConfig,
    client: httpx.Client,
    *,
    profile: BusinessProfile | None = None,
    strategy: str | None = None,
    use_gemini: str | None = None,
    allow_fallback_on_limit: bool | None = None,
    known_website: str = "",
    budget_controller: Any | None = None,
    domain_cache_get: Callable[[str], dict[str, Any] | None] | None = None,
    domain_cache_set: Callable[[str, dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Run strategy-aware search + website scraping + optional Gemini extraction for one query."""
    active_strategy = strategy or _default_strategy(config, profile)
    gemini_mode = use_gemini or (profile.use_gemini if profile is not None else "if_missing")
    allow_fallback = (
        allow_fallback_on_limit
        if allow_fallback_on_limit is not None
        else (profile.allow_fallback_on_limit if profile is not None else True)
    )
    skip_known = profile.skip_known_website_search if profile is not None else True
    sri_lanka_only = profile.phone_country_only if profile is not None else True
    max_alt_scrapes = profile.max_alt_scrapes if profile is not None else 4
    extract_price_flag = True if profile is None else profile.extraction.extract_prices

    def _can_call(provider: str, endpoint: str) -> bool:
        if budget_controller is None:
            return True
        return bool(budget_controller.can_call(provider, endpoint))

    def _record(provider: str, endpoint: str, *, status_code: int | None = None, note: str = "") -> None:
        if budget_controller is not None:
            budget_controller.record_call(provider, endpoint, status_code=status_code, note=note)

    def _set_active(label: str) -> None:
        if budget_controller is not None and hasattr(budget_controller, "set_active_provider"):
            budget_controller.set_active_provider(label)

    def _try_google_places() -> CandidateResult | None:
        if not config.google_places_api_key or not _can_call("google_places", "search_text"):
            return None
        _set_active("Google Places API")
        try:
            res = search_google_places(
                query,
                config.google_places_api_key,
                client,
                config.request_timeout,
                activity_name=activity_name,
                area=area,
                profile=profile,
            )
            _record("google_places", "search_text", status_code=200)
            return res
        except httpx.HTTPError as exc:
            _record("google_places", "search_text", status_code=_extract_status_code(exc), note=str(exc)[:120])
            return None

    def _try_serper(include_places: bool, include_search: bool) -> CandidateResult | None:
        if not config.serper_api_key:
            return None
        do_places = include_places and _can_call("serper", "places")
        do_search = include_search and _can_call("serper", "search")
        if not do_places and not do_search:
            return None
        _set_active("Serper.dev")
        try:
            res = search_serper(
                query,
                config.serper_api_key,
                client,
                config.request_timeout,
                activity_name=activity_name,
                area=area,
                profile=profile,
                include_places=do_places,
                include_search=do_search,
            )
            if do_places:
                _record("serper", "places", status_code=200)
            if do_search:
                _record("serper", "search", status_code=200)
            return res
        except httpx.HTTPError as exc:
            code = _extract_status_code(exc)
            if do_places:
                _record("serper", "places", status_code=code, note=str(exc)[:120])
            if do_search:
                _record("serper", "search", status_code=code, note=str(exc)[:120])
            return None

    def _try_ddg() -> CandidateResult | None:
        _set_active("DuckDuckGo Free Search")
        time.sleep(config.polite_delay_sec)
        try:
            res = search_duckduckgo_html(
                query,
                client,
                config.request_timeout,
                activity_name=activity_name,
                area=area,
                profile=profile,
            )
            _record("duckduckgo", "search", status_code=200)
            return res
        except httpx.HTTPError as exc:
            _record("duckduckgo", "search", status_code=_extract_status_code(exc), note=str(exc)[:120])
            return None

    def _try_osm(existing: CandidateResult | None) -> CandidateResult | None:
        _set_active("OpenStreetMap Nominatim")
        try:
            osm_q = f"{activity_name} {area}".strip() if area else activity_name
            osm = search_nominatim(osm_q, client, config.request_timeout, profile=profile)
            _record("nominatim", "search", status_code=200)
            if osm is not None:
                if existing is None:
                    return osm
                existing.address = existing.address or osm.address
                existing.phone = existing.phone or osm.phone
                existing.email = existing.email or osm.email
                existing.website = existing.website or osm.website
                if not existing.source_url:
                    existing.source_url = osm.source_url
            return existing
        except httpx.HTTPError as exc:
            _record("nominatim", "search", status_code=_extract_status_code(exc), note=str(exc)[:120])
            return existing

    def _run_search_strategy() -> CandidateResult | None:
        if active_strategy == "free_only":
            cand = _try_ddg()
            if cand is None or (not cand.address and not cand.website):
                cand = _try_osm(cand)
            return cand
        if active_strategy == "google_places_first":
            cand = _try_google_places()
            if cand is None and allow_fallback:
                cand = _try_serper(include_places=False, include_search=True)
                if cand is None:
                    cand = _try_ddg()
                if cand is None or (not cand.address and not cand.website):
                    cand = _try_osm(cand)
            return cand
        if active_strategy == "serper_first":
            # Preserve legacy behavior when no profile is passed or cost guardrails aren't restricting places
            if profile is None:
                cand = _try_serper(include_places=True, include_search=True)
            else:
                cand = _try_serper(include_places=False, include_search=True)
                if cand is None or (not cand.phone and not cand.address):
                    places_cand = _try_serper(include_places=True, include_search=False)
                    if places_cand is not None:
                        if cand is None:
                            cand = places_cand
                        else:
                            cand.name = cand.name or places_cand.name
                            cand.phone = cand.phone or places_cand.phone
                            cand.address = cand.address or places_cand.address
                            cand.maps_url = cand.maps_url or places_cand.maps_url
                            cand.website = cand.website or places_cand.website
            if cand is None and allow_fallback:
                cand = _try_ddg()
                if cand is None or (not cand.address and not cand.website):
                    cand = _try_osm(cand)
            return cand
        # cost_optimized (default): Free DDG/OSM first, then Serper /search only if missing/failed
        cand = _try_ddg()
        if cand is None or (not cand.address and not cand.website):
            cand = _try_osm(cand)
        if cand is None or (not cand.website and not cand.phone):
            serper_cand = _try_serper(include_places=False, include_search=True)
            if serper_cand is not None:
                if cand is None:
                    cand = serper_cand
                else:
                    cand.name = cand.name or serper_cand.name
                    cand.website = cand.website or serper_cand.website
                    cand.source_url = cand.source_url or serper_cand.source_url
                    cand.snippet = "\n".join(x for x in (cand.snippet, serper_cand.snippet) if x)
                    cand.alternatives.extend(serper_cand.alternatives)
                    if not cand.provider or "DuckDuckGo" in cand.provider or "Nominatim" in cand.provider:
                        cand.provider = serper_cand.provider
        return cand

    candidate: CandidateResult | None = None
    used_direct_shortcut = False

    # 0. Direct website shortcut ($0 search cost when row already includes a website URL)
    clean_known_site = _clean_tracking_params(known_website.strip())
    if clean_known_site and skip_known and config.scrape_websites:
        _set_active("Direct Website Scrape")
        used_direct_shortcut = True
        candidate = CandidateResult(
            name=activity_name,
            website=clean_known_site,
            source_url=clean_known_site,
            provider="Direct Website Scrape",
        )
    else:
        candidate = _run_search_strategy()

    if candidate is None:
        return {
            "matched_name": "",
            "email": "",
            "phone": "",
            "address": "",
            "website": "",
            "source_url": "",
            "maps_url": "",
            "public_price": "",
            "currency": "",
            "price_notes": "",
            "price_source": "",
            "provider": "None (No public match)",
            "source_provider": "none",
            "place_id": "",
            "confidence": "Low",
            "alternatives": [],
            "custom_fields": {},
        }

    emails: list[str] = [candidate.email] if candidate.email else []
    official_site_emails: set[str] = set()
    phones: list[str] = [candidate.phone] if candidate.phone else []
    addresses: list[str] = [candidate.address] if candidate.address else []
    snippet_prices: list[tuple[str, str, str]] = (
        extract_prices(candidate.snippet, profile=profile) if (candidate.snippet and extract_price_flag) else []
    )
    website_prices: list[tuple[str, str, str]] = []
    matched_name = candidate.name
    raw_text = ""
    custom_fields: dict[str, str] = {}

    if config.scrape_websites and candidate.website:
        candidate_site_type = classify_url_type(candidate.website, profile=profile)
        scraper = WebsiteScraper(timeout=config.request_timeout, max_subpages=config.max_subpages)
        scraped, page_text = _scrape_with_domain_cache(
            scraper,
            candidate.website,
            client,
            profile,
            domain_cache_get,
            domain_cache_set,
            budget_controller,
        )
        if page_text:
            raw_text = page_text.strip()
        if not matched_name and scraped.name:
            matched_name = scraped.name
        for e in scraped.emails:
            if _is_portal_or_directory_email(e, profile=profile):
                continue
            if candidate_site_type == "official_website":
                official_site_emails.add(e.lower())
            if e not in emails:
                emails.append(e)
        for p in scraped.phones:
            if p not in phones:
                phones.append(p)
        for a in scraped.addresses:
            if a not in addresses:
                addresses.append(a)
        for pr in scraped.prices:
            if pr not in website_prices:
                website_prices.append(pr)
        for k, v in scraped.custom_fields.items():
            if v and not custom_fields.get(k):
                custom_fields[k] = v

    # If a direct website shortcut returned zero contacts (e.g. JS-only/blocked site), fall back to search
    if used_direct_shortcut and not emails and not phones:
        fallback_cand = _run_search_strategy()
        if fallback_cand is not None:
            fb_same_name = bool(
                fallback_cand.name
                and (
                    normalize_company_name(activity_name) == normalize_company_name(fallback_cand.name)
                    or _same_business(activity_name, fallback_cand.website or "", fallback_cand.name, profile=profile)
                )
            )
            fb_is_dir_match = bool(fallback_cand.source_url and _is_trusted_directory(fallback_cand.source_url, profile=profile))
            if fb_same_name or fb_is_dir_match:
                candidate.provider = fallback_cand.provider
                if fallback_cand.email and fallback_cand.email not in emails:
                    emails.append(fallback_cand.email)
                if fallback_cand.phone and fallback_cand.phone not in phones:
                    phones.append(fallback_cand.phone)
                if fallback_cand.address and fallback_cand.address not in addresses:
                    addresses.append(fallback_cand.address)
                if fallback_cand.maps_url and not candidate.maps_url:
                    candidate.maps_url = fallback_cand.maps_url
                if fallback_cand.snippet:
                    candidate.snippet = "\n".join(x for x in (candidate.snippet, fallback_cand.snippet) if x)
            if fallback_cand.alternatives:
                candidate.alternatives.extend(fallback_cand.alternatives)
            if fallback_cand.extra_urls:
                candidate.extra_urls.extend(fallback_cand.extra_urls)
            if fallback_cand.website and _domain_key(fallback_cand.website) != _domain_key(candidate.website):
                fb_same_biz = _same_business(activity_name, fallback_cand.website, fallback_cand.name, profile=profile)
                fb_is_dir = _is_trusted_directory(fallback_cand.website, profile=profile)
                if fb_same_biz or fb_is_dir:
                    fb_scraper = WebsiteScraper(timeout=config.request_timeout, max_subpages=0 if fb_is_dir else 1)
                    fb_data, fb_text = _scrape_with_domain_cache(
                        fb_scraper,
                        fallback_cand.website,
                        client,
                        profile,
                        domain_cache_get,
                        domain_cache_set,
                        budget_controller,
                    )
                    for e in fb_data.emails:
                        if e not in emails:
                            emails.append(e)
                    for p in fb_data.phones:
                        if p not in phones:
                            phones.append(p)
                    for a in fb_data.addresses:
                        if a not in addresses:
                            addresses.append(a)
                    if fb_text:
                        raw_text = f"{raw_text}\n{fb_text}".strip()

    prices: list[tuple[str, str, str]] = list(website_prices)
    for sp in snippet_prices:
        if sp not in prices:
            prices.append(sp)

    if candidate.snippet:
        raw_text = f"{raw_text}\n{candidate.snippet}".strip() if raw_text else candidate.snippet

    if profile is not None:
        requested_keys = {cf.key for cf in profile.extraction.custom_fields}
        if "certifications" in requested_keys and not custom_fields.get("certifications") and raw_text:
            certs = extract_certifications(raw_text)
            if certs:
                custom_fields["certifications"] = ", ".join(certs)

    # Enrich additional reliable supplier websites in parallel (respecting profile max_alt_scrapes)
    if config.scrape_websites and candidate.alternatives and max_alt_scrapes > 0:
        alt_targets = [
            alt for alt in candidate.alternatives if alt.website and alt.website != candidate.website
        ][:max_alt_scrapes]
        if alt_targets:
            alt_scraper = WebsiteScraper(timeout=min(config.request_timeout, 5.0), max_subpages=0)

            def _scrape_alt(alt_item: SupplierOption) -> None:
                with httpx.Client(headers=DEFAULT_HEADERS) as alt_client:
                    alt_data, _ = _scrape_with_domain_cache(
                        alt_scraper,
                        alt_item.website,
                        alt_client,
                        profile,
                        domain_cache_get,
                        domain_cache_set,
                        budget_controller,
                    )
                if not alt_item.name and alt_data.name:
                    alt_item.name = alt_data.name
                if not alt_item.email and alt_data.emails:
                    alt_item.email = "; ".join(alt_data.emails[:2])
                if not alt_item.phone and alt_data.phones:
                    alt_item.phone = "; ".join(alt_data.phones[:2])
                if not alt_item.address and alt_data.addresses:
                    alt_item.address = alt_data.addresses[0]
                if not alt_item.public_price and alt_data.prices:
                    alt_item.public_price = alt_data.prices[0][0]
                    alt_item.currency = alt_data.prices[0][1]

            with ThreadPoolExecutor(max_workers=len(alt_targets)) as alt_pool:
                list(alt_pool.map(_scrape_alt, alt_targets))

    # Also scrape trusted industry directory profiles (e.g. EDB, DEA, SLTDA, Tea Board) to fill missing contacts
    # without ever overwriting the company's official website.
    scraped_directory = False
    if config.scrape_websites and (not emails or not phones or not addresses):
        dir_candidates: list[str] = []
        if candidate.source_url and _is_trusted_directory(candidate.source_url, profile=profile):
            dir_candidates.append(candidate.source_url)
        for u in candidate.extra_urls:
            if _is_trusted_directory(u, profile=profile) and u not in dir_candidates:
                dir_candidates.append(u)
        if dir_candidates:
            dir_scraper = WebsiteScraper(timeout=config.request_timeout, max_subpages=0)
            for dir_url in dir_candidates[:1]:
                if candidate.website and dir_url.rstrip("/") == candidate.website.rstrip("/"):
                    continue
                scraped_dir, dir_text = _scrape_with_domain_cache(
                    dir_scraper,
                    dir_url,
                    client,
                    profile,
                    domain_cache_get,
                    domain_cache_set,
                    budget_controller,
                )
                scraped_directory = True
                for e in scraped_dir.emails:
                    if e not in emails:
                        emails.append(e)
                for p in scraped_dir.phones:
                    if p not in phones:
                        phones.append(p)
                for a in scraped_dir.addresses:
                    if a not in addresses:
                        addresses.append(a)
                for k, v in scraped_dir.custom_fields.items():
                    if v and not custom_fields.get(k):
                        custom_fields[k] = v
                if dir_text:
                    raw_text = f"{raw_text}\n{dir_text}".strip() if raw_text else dir_text

    if config.scrape_websites and not prices and not candidate.website:
        for extra_url in candidate.extra_urls[:1]:
            if _is_trusted_directory(extra_url, profile=profile):
                continue
            extra_is_agg = _is_aggregator(extra_url, profile=profile)
            if extra_is_agg or not candidate.name or _same_business(candidate.name, extra_url, "", profile=profile):
                scraper = WebsiteScraper(timeout=config.request_timeout, max_subpages=0)
                scraped_extra, extra_text = _scrape_with_domain_cache(
                    scraper,
                    extra_url,
                    client,
                    profile,
                    domain_cache_get,
                    domain_cache_set,
                    budget_controller,
                )
                if scraped_extra.prices:
                    prices.extend(scraped_extra.prices)
                if scraped_extra.emails and not emails:
                    for e in scraped_extra.emails:
                        if _is_email_plausible_for_business(
                            e,
                            "",
                            matched_name or activity_name,
                            profile=profile,
                            from_official_site=not extra_is_agg,
                        ):
                            emails.append(e)
                # Do not blindly adopt a third-party listing portal hotline as the business's primary phone
                if scraped_extra.phones and not phones and not extra_is_agg:
                    phones.extend(scraped_extra.phones)
                if extra_text:
                    raw_text = f"{raw_text}\n{extra_text}".strip()
                break

    primary_site_type = classify_url_type(candidate.website, profile=profile) if candidate.website else "empty"
    public_price, currency, price_notes, price_source = _pick_best_price(
        website_prices,
        snippet_prices,
        activity_name,
        website_url_type=primary_site_type,
    )

    price_required = profile is None or profile.completion.mode == "contact_and_price"
    needs_gemini = (not emails) or (not phones) or (not addresses) or (price_required and not public_price)
    gemini_blocked_domains = DIRECTORY_OPERATOR_EMAIL_DOMAINS
    if (
        gemini_mode == "if_missing"
        and config.gemini_api_key
        and raw_text
        and needs_gemini
        and _can_call("gemini", "extract")
    ):
        _set_active("Gemini AI")
        ai_data = extract_with_gemini(
            activity_name,
            area,
            raw_text,
            config.gemini_api_key,
            client,
            profile=profile,
            blocked_email_domains=gemini_blocked_domains,
        )
        _record("gemini", "extract", status_code=200 if ai_data is not None else None)
        if ai_data:
            if not matched_name and ai_data.get("matched_name"):
                matched_name = ai_data["matched_name"]
            if not emails and ai_data.get("email"):
                ai_email = ai_data["email"]
                if _is_email_plausible_for_business(
                    ai_email,
                    candidate.website,
                    matched_name or activity_name,
                    profile=profile,
                    from_official_site=False,
                ):
                    emails.append(ai_email)
            if not phones and ai_data.get("phone"):
                phones.append(ai_data["phone"])
            if not addresses and ai_data.get("address"):
                addresses.append(ai_data["address"])
            if extract_price_flag and not public_price and ai_data.get("public_price"):
                ai_notes = ai_data.get("price_notes") or ""
                if _price_matches_query_context(activity_name, ai_notes):
                    public_price = ai_data["public_price"]
                    currency = ai_data.get("currency") or currency
                    # If price came from site text vs snippet-only text, label honestly
                    if candidate.website and primary_site_type == "official_website" and ai_notes.lower() not in (candidate.snippet or "").lower():
                        price_notes = ai_notes
                        price_source = "official_website"
                    else:
                        price_notes = ai_notes if ai_notes.startswith("[Reference snippet]") else f"[Reference snippet] {ai_notes}".strip()
                        price_source = "search_snippet"
            for k, v in (ai_data.get("custom_fields") or {}).items():
                if v and not custom_fields.get(k):
                    custom_fields[k] = v

    maps_url = candidate.maps_url or _build_google_maps_url(matched_name, addresses[0] if addresses else "")
    fallback_source_url = candidate.source_url or candidate.website or maps_url
    reliable_alts = [
        alt.to_dict()
        for alt in _dedupe_options(candidate.alternatives, matched_name, candidate.website)
    ]

    if sri_lanka_only:
        phones = [p for p in phones if is_sri_lanka_phone(p)]

    if not emails and not phones and not public_price and reliable_alts:
        def _alt_rank(alt: dict[str, str]) -> tuple[int, int, int, int]:
            has_em = 1 if alt.get("email") else 0
            raw_ph = alt.get("phone") or ""
            has_ph = 1 if (raw_ph and (not sri_lanka_only or is_sri_lanka_phone(raw_ph))) else 0
            has_pr = 1 if alt.get("public_price") else 0
            alt_site = alt.get("website") or ""
            has_official_site = 1 if (alt_site and classify_url_type(alt_site, profile=profile) == "official_website") else 0
            return (has_ph + has_em + has_pr, has_pr, has_ph, has_official_site)

        best_idx = max(range(len(reliable_alts)), key=lambda i: _alt_rank(reliable_alts[i]))
        best_alt = reliable_alts[best_idx]
        if best_alt.get("phone") or best_alt.get("email") or best_alt.get("public_price"):
            old_type = url_type_label(classify_url_type(candidate.website or fallback_source_url, profile=profile)) or "Landmark / Listing"
            old_primary = {
                "name": matched_name,
                "phone": "",
                "email": "",
                "address": addresses[0] if addresses else "",
                "website": candidate.website if classify_url_type(candidate.website, profile=profile) == "official_website" else "",
                "source_url": fallback_source_url,
                "public_price": "",
                "currency": "",
                "source_type": old_type,
            }
            reliable_alts.pop(best_idx)
            if old_primary["name"]:
                reliable_alts.append(old_primary)
            matched_name = best_alt.get("name") or matched_name
            if best_alt.get("email"):
                emails = [best_alt["email"]]
            if best_alt.get("phone"):
                phones = [
                    p.strip()
                    for p in best_alt["phone"].split(";")
                    if p.strip() and (not sri_lanka_only or is_sri_lanka_phone(p.strip()))
                ]
            if best_alt.get("address"):
                addresses = [best_alt["address"]]
            if best_alt.get("website"):
                candidate.website = best_alt["website"]
            if best_alt.get("source_url"):
                fallback_source_url = best_alt["source_url"]
            if best_alt.get("public_price"):
                public_price = best_alt["public_price"]
                currency = best_alt.get("currency") or ""
                price_notes = f"From {matched_name}"
                price_source = "official_website" if (
                    best_alt.get("website") and classify_url_type(best_alt["website"], profile=profile) == "official_website"
                ) else "alternative_supplier"
            maps_url = _build_google_maps_url(matched_name, addresses[0] if addresses else "")

    if sri_lanka_only:
        phones = [p for p in phones if is_sri_lanka_phone(p)]
    emails = [e for e in emails if not _is_portal_or_directory_email(e, profile=profile)]

    # Final safety: never keep a directory/third-party/social URL as primary company website
    # when we have an official company-owned website available.
    if candidate.website and classify_url_type(candidate.website, profile=profile) != "official_website":
        demoted_url = candidate.website
        candidate.website = ""
        if not fallback_source_url:
            fallback_source_url = demoted_url
        for alt in reliable_alts:
            alt_w = alt.get("website") or ""
            if alt_w and classify_url_type(alt_w, profile=profile) == "official_website":
                candidate.website = alt_w
                break

    primary_url = _clean_tracking_params(candidate.website or fallback_source_url)
    primary_url_type = classify_url_type(primary_url, profile=profile)
    primary_source_type = url_type_label(primary_url_type)

    has_contact = bool(emails or phones)
    price_required_mode = profile is None or profile.completion.mode == "contact_and_price"
    has_primary_value = has_contact and (public_price if price_required_mode else True)
    has_official_site = bool(candidate.website and classify_url_type(candidate.website, profile=profile) == "official_website")
    name_matches = bool(
        matched_name
        and (
            normalize_company_name(activity_name) == normalize_company_name(matched_name)
            or _same_business(activity_name, primary_url, matched_name, profile=profile)
        )
    )
    # Require a verified phone or an email directly matching/scraped from the official site for High confidence
    email_verified_for_site = any(
        e.lower() in official_site_emails
        or _is_email_plausible_for_business(
            e,
            candidate.website,
            matched_name or activity_name,
            profile=profile,
            from_official_site=False,
        )
        for e in emails
    )
    contact_verified = bool(phones) or email_verified_for_site
    # Price must come from the matched official website itself to earn High confidence when prices are required
    price_is_same_source = (not price_required_mode) or (price_source == "official_website")
    if has_primary_value and has_official_site and name_matches and price_is_same_source and contact_verified:
        confidence = "High"
    elif has_contact and primary_url_type in ("official_website", "trusted_directory", "third_party_listing"):
        confidence = "Medium"
    elif has_contact or public_price:
        confidence = "Medium" if (name_matches or price_source == "official_website") else "Low"
    else:
        confidence = "Low"

    src_prov = "google_places" if candidate.provider == "Google Places API" else (
        "serper" if candidate.provider == "Serper.dev" else (
            "direct_scrape" if candidate.provider == "Direct Website Scrape" else "free_web"
        )
    )

    return {
        "matched_name": matched_name,
        "email": "; ".join(emails[:2]),
        "phone": "; ".join(phones[:2]),
        "address": addresses[0] if addresses else "",
        "website": _clean_tracking_params(candidate.website),
        "source_url": _clean_tracking_params(fallback_source_url),
        "source_type": primary_source_type,
        "maps_url": maps_url,
        "public_price": public_price,
        "currency": currency,
        "price_notes": price_notes,
        "price_source": price_source,
        "provider": candidate.provider,
        "source_provider": src_prov,
        "place_id": candidate.place_id,
        "confidence": confidence,
        "alternatives": reliable_alts,
        "custom_fields": custom_fields,
    }
