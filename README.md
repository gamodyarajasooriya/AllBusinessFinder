# Multi-Business Data & Lead Finder (BSL Tours / Spices / Stays & More)

A profile-driven web app and CLI tool originally built for **BSL Tours** and generalized to support **any business or industry** (e.g., tour activities, spice exporters/wholesalers, Airbnb/villa property managers, tea, logistics, etc.) with **proper cost guardrails**, **configurable search strategies**, and **ToS-safe SQLite caching**.

See [PROPOSAL.md](PROPOSAL.md) for the full Stage 1 & Stage 2 architecture plan.

---

## Key Features (Stage 1)

- **Business Profiles (`profiles/`):** Swap industries purely via JSON config — zero code changes required:
  - `bsl_tours.json` — Sri Lankan tour activities, retail prices, `bestsrilankatours.com` excluded, blocks `per night`.
  - `spices_wholesale.json` — B2B exporters/suppliers, Phone + (Email or Website) completion rule (no price required), extracts `contact_person`, `certifications`, `main_products`, `moq`, trusts official directories (EDB, DEA, Spice Council, IPC).
  - `airbnb_stays.json` — Villa/property managers, allows `per night` / `room rate`, extracts nightly rates, bedrooms, booking links.
- **Two Input Modes:**
  - **Enrichment Mode:** Upload any `.xlsx` or `.csv` file with automatic column mapping, optional `Location`, combined `/` cell splitting (`Email / Website`, multiple phones), **auto-deduplication**, **fill-missing-only** preservation, and **direct website scraping ($0)** when a URL already exists.
  - **Discovery Mode:** Enter a business category/keyword + areas (no file needed) to discover, deduplicate, enrich, and export leads.
- **Configurable Search Strategies:** Choose per run via UI dropdown or CLI (`--strategy`):
  - `cost_optimized` — Cache → Free Search (`DDG/OSM`) → Scrape → Serper `/search` (if missing) → Gemini (if missing)
  - `free_only` — Cache → Free Search → Scrape ($0)
  - `serper_first` — Cache → Serper (`/search`, `/places` only if missing phone/address) → Scrape → Gemini
  - `google_places_first` — Cache → Google Places API (skips free search) → Scrape → Gemini
  - Separate **Gemini AI toggle** (`if_missing` / `off`) and **Strict vs. Fallback** toggle.
- **Cost Guardrails & Telemetry:**
  - **Live pre-run cost estimate** (subtracts cache hits, skipped complete rows, duplicates, and direct-scrape URLs).
  - Hard caps (`max_budget_usd`, `max_gemini_calls`, per-provider caps) + **HTTP 401/402/429 circuit breaker**.
  - **Live Stop button** with graceful **partial Excel export**.
  - **Persistent Usage Ledger & Manual Starting Balance** tracker (today / month / all-time).
  - Configurable unit pricing in `config/pricing.json`.
- **SQLite (`SQLAlchemy` + `Alembic`) & ToS-Safe Smart Cache:**
  - Replaces in-memory `JOBS` and flat JSON cache with persistent **SQLite (WAL mode)** at `data/app.db` (swap `DATABASE_URL` to PostgreSQL/Supabase in Stage 2).
  - Composite cache key (`query + strategy + provider + requested_fields_hash + profile_version`) with `fetched_at` / `expires_at` TTL metadata.
  - **Google Places ToS:** stores `place_id` indefinitely; restricts Place content to short temporary TTL (`google_places_temp_hours`).
  - Domain-level scrape cache avoids re-fetching the same public website.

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
