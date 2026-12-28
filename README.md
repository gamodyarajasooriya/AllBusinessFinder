# Multi-Business Data & Lead Finder (BSL Tours / Spices / Stays & More)

A profile-driven web app and CLI tool originally built for **BSL Tours** and generalized to support **any business or industry** (e.g., tour activities, spice exporters/wholesalers, Airbnb/villa property managers, tea, logistics, etc.) with **proper cost guardrails**, **configurable search strategies**, and **ToS-safe SQLite caching**.

See [PROPOSAL.md](PROPOSAL.md) for the full Stage 1 & Stage 2 architecture plan.

---

## Key Features (Stage 1)

### 1. Any-Industry Business Profiles (No Coding Needed)
- **Built-in Starter Profiles (`profiles/`):**
  - **BSL Tours (`bsl_tours.json`):** Built for Sri Lankan tour activities — collects retail prices, blocks `per night` hotel rates, and excludes `bestsrilankatours.com`.
  - **Spices & Wholesale (`spices_wholesale.json`):** Built for B2B exporters and suppliers — marks a row complete with **Phone + (Email or Website)** (no price required), extracts `contact_person`, `certifications`, `main_products`, and `moq`, and trusts official directories (EDB, DEA, Spice Council, IPC).
  - **Airbnb & Stays (`airbnb_stays.json`):** Built for villa and property managers — allows `per night` / `room rate` pricing and extracts nightly rates, bedrooms, and booking links.
- **Create & Edit Profiles in the Web UI:** Use **`+ New`**, **`Edit`**, and **`Delete`** right inside the app to set up new industries (e.g., Tea Exporters, Restaurants, Logistics, Clinics) with your own country, phone rules, completion criteria, keyword presets, and custom output columns — no JSON editing or code changes required (`bsl_tours` default stays protected).

### 2. Two Ways to Find & Enrich Leads
- **Excel / CSV Enrichment Mode:**
  - Upload any `.xlsx` or `.csv` file with automatic column mapping and a **5-row live preview** before running.
  - Supports optional `Location`, smart `/` cell splitting (`Email / Website`, multiple phones), **auto-deduplication**, **fill-missing-only** protection (skips already-complete rows at $0), and **direct website scraping ($0)** whenever a URL is already in your sheet.
- **Discovery Mode (No File Needed):**
  - Pick or type a business category/keyword and select multiple cities/areas using **searchable dropdown pickers** (with quick presets and custom typing).
  - Automatically finds, deduplicates, filters out listicles/directories/associations, and enriches matching businesses from scratch.

### 3. Flexible Search Strategies & Cleaner Results
- **Choose Your Strategy Per Run:** Switch between `cost_optimized` (Free DDG/OSM first → Serper `/search` only if missing), `free_only` ($0), `serper_first`, and `google_places_first` from the UI or CLI (`--strategy`).
- **Gemini AI & Fallback Controls:** Toggle Gemini (`if_missing` or `off`) and choose **Strict Mode** vs. **Fallback Mode** when paid API limits are reached.
- **Smart Quality & Accuracy Filters:**
  - Prioritizes **official company websites** over trusted directories and third-party portals/OTAs.
  - Falls back to a site's **root homepage + `/contact`** ($0 extra API cost) if a subpage lacks phone or email details.
  - Strips ad tracking parameters (`srsltid`, `utm_*`), blocks junk/portal emails and dummy repeated-digit phones, and caps confidence (`High` requires an official site, name match, and verified contact/price).

### 4. Cost Guardrails, Pre-Run Estimate & Live Tracking
- **Before You Start (Pre-Run Cost Estimate):** As soon as you upload a file, pick areas, or switch strategies, the app calculates expected API calls and approximate USD value — automatically subtracting cache hits, already-complete rows, duplicate names, and `$0` direct-scrape URLs. *(It also notes whether you're in 100% Free Mode or using free-tier/free-signup credits before any real spend occurs.)*
- **While Running (Live Spend & Progress):** During a job, you can watch the **active API/provider** being called right now, **live running cost (`$`)** updating row-by-row, **completion progress**, and **estimated time remaining (ETA)**.
- **Hard Limits & Safety Stops:** Set `max_budget_usd`, `max_gemini_calls`, and per-provider caps before starting. If a limit is hit (or an API returns `401 / 402 / 429`), the circuit breaker pauses/stops safely — and you can click **Stop** anytime while keeping all partial results ready to export.
- **After Running (Credits & Usage Dashboard):** View today's, this month's, and all-time usage alongside optional manual starting balances, with unit rates configured in `config/pricing.json`.

### 5. Polished Web UI & Exports
- **Built for Everyday Use:** Dark/Light mode toggle, quick row presets (`Test 5`, `Test 15`, `50 rows`, `All`), live ETA progress, Job History tab, and `localStorage` preferences.
- **Fast Review & Action:** Quick filter chips (`All`, `Complete`, `High Conf.`, `Missing Email`, `Missing Phone`), clickable `mailto:` / `tel:` / WhatsApp (`WA`) links, one-click copy buttons, **`Retry Missing`** for incomplete rows, and both **Excel (`.xlsx`)** and **CSV (`.csv`)** exports.

### 6. Persistent Storage & ToS-Safe Smart Cache
- **SQLite + Alembic Ready:** Stores jobs, results, usage logs, and caches in `data/app.db` (SQLite WAL mode) via `SQLAlchemy` + `Alembic` — ready to switch `DATABASE_URL` to PostgreSQL/Supabase in Stage 2.
- **Smart Expiry & Cache Keys:** Separates cached results by query, strategy, provider, requested fields, and profile version, with automatic expiry (`expires_at` TTL) by data type so stale prices or contacts refresh automatically (failed/no-match rows are never cached).
- **Google Places ToS Compliance:** Stores `place_id` long-term while keeping general Google Places content under a short temporary TTL (`google_places_temp_hours`).
- **Official-Site Domain Cache:** Avoids re-scraping the same company website repeatedly, while bypassing domain cache on multi-company directories and aggregators so contacts never mix across businesses.

---

## Excel Output (4 Tabs)

Your original `.xlsx` tabs stay completely untouched. The exported workbook adds 4 summary tabs at the front (names adapt per profile):

1. **`Activity Public Data` / `Supplier Public Data` / `Stays Public Data`** — Main enriched table including custom profile fields, clickable links, provider used, confidence, and completion status.
2. **`All Supplier Options`** — Every primary and alternative reliable supplier/operator found (1 row per option).
3. **`Needs Call List` / `Needs Research List` / `Needs Follow-up List`** — Filtered rows still missing required fields, with blank outcome columns for your team.
4. **`Area Summary` / `Location Summary`** — Counts of total, complete, remaining action items, emails, and phones per location.

---

## Quick Start

```powershell
# 1. Install dependencies
pip install -r requirements.txt

# 2. (Optional) Copy .env template and add API keys
Copy-Item .env.example .env

# 3. Run database migrations (also auto-initializes on startup)
alembic upgrade head

# 4. Run the Web App (opens http://127.0.0.1:8001, or pass --port)
python app.py
```

### CLI Usage

```powershell
# BSL Tours (default profile)
python cli.py --input "path\to\bsl_rates.xlsx" --areas Ella --limit 10

# Spices B2B Excel/CSV enrichment with budget cap
python cli.py --profile spices_wholesale --input "path\to\spices.xlsx" --strategy cost_optimized --max-budget 0.50

# Discovery Mode (no input file required)
python cli.py --profile airbnb_stays --mode discover --discover-keyword "villa management" --areas Ella Galle --max-results 10
```

---

## Running Tests

```powershell
python -m pytest -v
```
