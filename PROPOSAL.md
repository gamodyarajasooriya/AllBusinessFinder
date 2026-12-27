# Proposal: Upgrading BSL Tours Activity Finder into a Multi-Business Data & Lead Finder

## Goal
Right now, the tool works well for **BSL Tours**, but the logic is hardcoded for Sri Lankan tour activities (sheet names, tour keywords, price filters, phone format, etc.). The goal is to restructure it so we can reuse the same platform for **any business or industry** (Airbnb/property management, Spices suppliers, Restaurants, Logistics, etc.) with **proper cost guardrails**, flexible API selection, ToS-safe caching, and clear separation between businesses.

To keep things practical and low-risk, this plan rolls out in **2 stages**.

---

## Stage 1: Flexible Engine + Cost Guardrails (Implemented & Verified)
Keep BSL Tours working exactly as it does today, while moving all business-specific rules out of the code into configurable **Business Profiles** — manageable directly from the Web UI with no code changes.

### 1. Two Input Modes & Smart Input Hygiene
- **Enrichment Mode (current):** Upload any `.xlsx` / `.csv` file and map your own columns (e.g., Business/Keyword, optional Location, Country, optional existing Phone/Email/Website) instead of requiring a fixed `Activities` sheet.
  - **Optional Location:** Blank locations fall back cleanly to the configured country instead of failing.
  - **Smart Cell Splitting & Fill-Missing-Only:** Splits combined cells (e.g., `Email / Website` or multiple phones separated by `/`), preserves existing valid data without overwriting it, and skips rows that are already complete.
  - **Auto Deduplication:** Normalizes company/entity names (stripping legal suffixes, punctuation, extra spacing) before calling APIs so duplicate rows aren't billed twice.
  - **Direct Scrape If Website Exists:** When a row already includes a website URL, scrapes it directly ($0) instead of spending a search credit first.
- **Discovery Mode (No File Needed):** Enter or pick a category/keyword + multiple cities/areas via searchable comboboxes to discover, deduplicate, and export matching businesses (automatically filtering out listicles, directories, and associations).

### 2. Configurable Business Profiles (Templates)
Each industry gets its own profile defining search rules, excluded domains, **trusted industry directories**, price/data keywords, noise filters, price ranges, country/phone rules, **completion rules** (what counts as "Complete" vs. "Needs Call/Research"), AI extraction prompt, cache TTLs, and custom output columns:
- **BSL Tours Profile:** Complete = `Contact + Price`; extracts public ticket/tour prices, Sri Lanka focus, blocks `per night` and `bestsrilankatours.com`.
- **Airbnb / Stays Profile:** Complete = `Contact + Nightly Rate` (configurable); allows `per night` / `room rate`, extracts nightly rates, booking links, and property manager contacts.
- **Spices / Wholesale Profile (Example B2B Template):** Complete = `Phone + (Email or Website)` *(no price required)*; removes `"spice"` from generic stopwords, extracts custom fields like `contact_person`, `certifications`, `main_products`, and MOQ/export info, and allows `trusted_directory_domains` (e.g., EDB, DEA, Spice Council, IPC) instead of blindly skipping directories.
- **No-Code Profile Builder (UI):** Create, edit, and delete custom Business Profiles directly in the Web UI (`+ New` / `Edit` / `Delete`), including country/phone rules, completion mode, custom output fields, and keyword presets (`bsl_tours` default is protected).
- **Future Industries:** Tea, Logistics, Clinics, Restaurants, etc. can be added in seconds from the UI or via JSON — no code changes required. *(Trusted directories are configurable per profile, e.g., Tea Board for tea, SLTDA for hotels.)*

### 3. Configurable Search Strategy (Default + User Override)
Each profile defines a **default search strategy** (clearly shown in the UI as **`Default: ...`**), and users can switch strategies per job via a simple dropdown (subject to admin/budget permissions):

| Mode | Execution Order *(Cache always checked first)* | Best For | Cost |
|---|---|---|---|
| **Cost-Optimized *(Default)*** | `Cache` → Free Search (`DDG/OSM`) → Scrape → *only if missing:* `Serper /search` → `Gemini` | General runs with low spend | Low |
| **Free Only** | `Cache` → `DDG/OSM` → Scrape | Testing & low-priority leads | $0 |
| **Serper First (Balanced)** | `Cache` → `Serper` (`/search`, `/places` only if needed) → Scrape → `Gemini` *(if missing)* | Large batches, fast & reliable | Medium |
| **Google Places First (High Accuracy)** | `Cache` → **Google Places API** *(skips free methods)* → Scrape → `Gemini` *(if missing)* | Businesses needing verified phones, addresses & Maps links | Higher |

- **Separate Gemini AI toggle:** `Off` or `Only if key fields are missing` (never called blindly on every row).
- **Strict vs. Fallback switch:** When running a paid mode like *Google Places First*, choose either **Strict Mode** (pause/stop on limit or error so free data isn't mixed in) or **Fallback Mode** (automatically drop to free search, clearly tagged in the `Provider` column).
- **Admin Control:** Admins can restrict which strategies (`allowed_strategies`) each business/tenant is allowed to use.

### 4. Smart Cache Design (Proper Keys, Freshness & Google Places ToS)
- **Composite Cache Key** *(prevents mixing results from different modes or requirements)*:
  `normalized_query + country/area + strategy + provider + requested_fields_hash + profile_version` *(plus `tenant_id` for private entries)*.
- **Freshness stored as metadata (not inside the key):** `fetched_at` and `expires_at` are stored as database columns and checked at lookup time (`expires_at = fetched_at + TTL`). Users can also bypass cache anytime for a fresh lookup.
- **Configurable TTLs by data type** *(since APIs don't return expiry dates)*:
  - Public prices / rates → **3–7 days**
  - Website contact details → **14–30 days**
  - Discovery / search URLs → **7–14 days**
  - Failed / no-match lookups → **Not cached** (so they can be retried)
- **Domain-level caching (Official Sites Only):** Avoids re-scraping or re-running AI on official company websites already fetched within TTL, while **bypassing** domain cache on multi-company directories and aggregators so contacts never leak across businesses.
- **Official Website Priority & Data Hygiene:** Prioritizes company-owned domains over trusted directories and third-party portals/OTAs, strips tracking parameters (`srsltid`, `utm_*`), rejects junk/system emails and dummy repeated-digit phones, falls back to a site's root homepage + `/contact` when a subpage lacks contacts, and caps confidence (`High` requires an official site, name match, and verified contact/price).
- **Google Places ToS Compliance:** Each cached record is tagged with `source_provider` and `policy_type`:
  - `place_id` can be stored **indefinitely** (with refresh handling if IDs change).
  - General Google Places content (name, phone, address, ratings, etc.) is **not warehoused long-term** — restricted to short temporary caching/auto-purge (and max 30 days where permitted for specific transient fields like coordinates), aligned with Google Maps Platform Terms of Service.
- **Isolation:** Uploaded files, jobs, outputs, API keys, and quotas stay strictly private per business. Non-restricted public website snapshots can optionally be shared via cache to avoid paying twice for the same public site.

### 5. Cost Guardrails & Live Usage Visibility
- **Live pre-run estimate:** Switching strategies or uploading rows immediately updates estimated API calls and approximate cost before clicking Start (minus valid cache hits).
- **Hard limits (per job & per business):** Max rows, max budget/credits, max calls per provider (Google Places / Serper / Gemini), and configurable max alternative website scrapes.
- **Safety stops & circuit breaker:** Live **Stop** button + automatic stop when limits hit (saving partial results so nothing is lost), plus automatic pause/fallback on `401 / 402 / 429`.
- **Configurable unit pricing:** API cost rates live in config rather than hardcoded (Google Places pricing varies by SKU/fields requested).
- **Live Credit & Provider Dashboard:** Displays the **active API/provider**, **live calls/credits used** (job, day, month), and **remaining app quota** against set limits, alongside Dark/Light UI, live ETA, quick result filters, clickable `mailto:` / `tel:` / WhatsApp links, **CSV + Excel** exports, and **Retry Missing** for incomplete rows.
  - *Note:* Serper and Google don't provide a simple API endpoint to pull live account balances from their dashboards, so we'll support an optional **manual starting balance** (deducting each call locally) alongside error-based fallback if credits run out.

### 6. Reliable Storage (`SQLite` via `SQLAlchemy` + `Alembic`)
- Replaces in-memory `JOBS` (lost on restart) and flat `lookup_cache.json` (slow/unsafe for concurrent runs) with **SQLite** (WAL mode) — zero setup and $0 infra cost for Stage 1.
- Sets up **`SQLAlchemy` + `Alembic` migrations** from day one so upgrading to PostgreSQL later requires no core rewrite.

---

## Stage 2: Full Multi-Tenant Cloud Platform (When Scaling to Teams / External Clients)
Once Stage 1 is validated internally, we can scale to production cleanly:
- **Database Upgrade:** Switch `DATABASE_URL` from `SQLite` to managed **PostgreSQL / Supabase** for concurrent multi-user workloads, automated backups, and strict Row-Level Security.
- **Schema & Data Migration Plan:** Use **`Alembic`** to create the PostgreSQL schema, plus a **data migration & verification script** to transfer `tenants`, `profiles`, `jobs`, `api_usage_ledger`, and ToS-safe cache rows from Stage 1 SQLite.
- **Persistent Storage (No Ephemeral Disk Loss):** Cloud deployments can wipe local files on restart/redeploy, so uploaded `.xlsx`/`.csv` files and exported workbooks move to persistent **Object Storage** (Supabase Storage / AWS S3 / Cloudflare R2).
- **Auth & Tenant Workspaces:** User logins with `tenant_id` isolation across every table and job.
- **Key Management & Workers:** Support **BYOK** (each business brings its own API keys) or **central company keys** with strict monthly credit caps and `allowed_strategies`, plus a background job queue and monthly usage reports.

---

## Real-World Fit & Limitations
The **platform architecture** fits virtually any industry, though **expected data coverage** depends on the business type and should be reflected in each profile:
- **Platform-walled / Login-only data:** Airbnb hides individual host phones/emails and blocks direct scraping; social-only shops keep details in bios/DMs. Best targets are **property/villa management companies**, official websites, and Google Maps listings.
- **Quote-based B2B pricing:** Industries like spices wholesale, logistics, or manufacturing rarely list exact prices publicly — profiles should prioritize **emails, WhatsApp numbers, addresses, product catalogs, and certifications**.
- **JS-heavy / Bot-protected sites:** Lightweight scraping (`httpx` + `BeautifulSoup`) may miss data on JavaScript-rendered or Cloudflare-protected sites without a headless browser.
- **Low-online-presence local businesses:** Businesses without websites rely mainly on Google Places / Maps rather than free web search.
- **Compliance & Polite Scraping:** Respect rate limits and `robots.txt`, and keep Google Places storage aligned with Google's Terms of Service.
