"""Command-line runner for the Multi-Business Data & Lead Finder (BSL Tours, Spices, Airbnb, etc.)."""

from __future__ import annotations

import argparse
from pathlib import Path

from dotenv import load_dotenv

from src.discovery import discover_businesses
from src.excel_io import EnrichedActivity, build_enriched_workbook, load_activities, load_mapped_rows
from src.guardrails import BudgetController, JobLimits
from src.pipeline import enrich_activities
from src.profiles import load_profile
from src.providers import SearchConfig
from src.storage import get_storage


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Enrich an Excel/CSV list or discover businesses with configurable profiles and cost guardrails."
    )
    parser.add_argument("--input", "-i", default="", help="Path to input .xlsx or .csv file (required for enrich mode)")
    parser.add_argument("--output", "-o", default="", help="Path for the enriched .xlsx output file")
    parser.add_argument("--profile", "-p", default="bsl_tours", help="Business profile ID (e.g. bsl_tours, spices_wholesale, airbnb_stays)")
    parser.add_argument("--mode", choices=["enrich", "discover"], default="enrich", help="Run mode: enrich or discover")
    parser.add_argument("--discover-keyword", default="", help="Category/keyword for discover mode (e.g. 'villa management')")
    parser.add_argument("--max-results", type=int, default=10, help="Max businesses to discover per area")
    parser.add_argument("--strategy", default="", help="Search strategy override (free_only, cost_optimized, serper_first, google_places_first)")
    parser.add_argument("--gemini", choices=["off", "if_missing"], default="", help="Gemini AI extraction toggle")
    parser.add_argument("--strict", action="store_true", help="Disable fallback to free search on limit/error")
    parser.add_argument("--max-budget", type=float, default=None, help="Hard USD budget cap for this run")
    parser.add_argument("--sheet", default="", help="Sheet name for .xlsx input")
    parser.add_argument("--areas", nargs="*", default=[], help="Optional area/location filter (e.g. --areas Ella Mirissa)")
    parser.add_argument("--limit", type=int, default=0, help="Max rows to process (0 = all)")
    parser.add_argument("--no-scrape", action="store_true", help="Skip visiting matched websites")
    parser.add_argument("--no-cache", action="store_true", help="Ignore cached lookups")
    parser.add_argument("--no-dedupe", action="store_true", help="Disable automatic duplicate merging")
    parser.add_argument("--overwrite", action="store_true", help="Overwrite existing contact fields instead of fill-missing-only")
    return parser.parse_args()


def main() -> int:
    load_dotenv()
    args = parse_args()

    profile = load_profile(args.profile)
    strategy = args.strategy or profile.default_strategy
    gemini_mode = args.gemini or profile.use_gemini
    allow_fallback = not args.strict if args.strict else profile.allow_fallback_on_limit
    config = SearchConfig.from_env()
    config.scrape_websites = not args.no_scrape
    storage = get_storage()
    budget = BudgetController(
        tenant_id="default",
        limits=JobLimits(max_budget_usd=args.max_budget),
        storage=storage,
        allow_fallback_on_limit=allow_fallback,
    )

    input_path: Path | None = None
    if args.mode == "discover":
        if not args.discover_keyword:
            print("--discover-keyword is required in discover mode.")
            return 1
        rows = discover_businesses(
            args.discover_keyword,
            args.areas,
            profile=profile,
            config=config,
            strategy=strategy,
            max_results_per_area=args.max_results,
            budget_controller=budget,
        )
        output_path = Path(args.output) if args.output else Path(f"output/discovered_{profile.profile_id}.xlsx")
        print(f"Discovered {len(rows)} businesses for '{args.discover_keyword}' ({profile.display_name})")
    else:
        if not args.input:
            print("--input is required in enrich mode.")
            return 1
        input_path = Path(args.input)
        if not input_path.exists():
            print(f"Input file not found: {input_path}")
            return 1
        output_path = Path(args.output) if args.output else input_path.with_name(f"{input_path.stem}_enriched.xlsx")
        if profile.export.use_legacy_bsl_layout and not args.sheet and input_path.suffix.lower() == ".xlsx":
            rows = load_activities(input_path)
        else:
            rows = load_mapped_rows(input_path, filename=input_path.name, sheet_name=args.sheet, profile=profile)
        if args.areas:
            allowed = {a.strip().lower() for a in args.areas}
            rows = [r for r in rows if r.area.strip().lower() in allowed]
        if args.limit > 0:
            rows = rows[: args.limit]
        print(f"Loaded {len(rows)} rows from {input_path.name} using profile '{profile.profile_id}' ({strategy})")

    def _progress(done: int, total: int, item: EnrichedActivity) -> None:
        print(f"[{done}/{total}] {item.source.area or profile.country_name} | {item.source.activity} -> {item.status} ({item.matched_name or 'No match'})")

    results = enrich_activities(
        rows=rows,
        config=config,
        use_cache=not args.no_cache,
        progress_callback=_progress,
        profile=profile,
        storage=storage,
        strategy=strategy,
        use_gemini=gemini_mode,
        allow_fallback_on_limit=allow_fallback,
        budget_controller=budget,
        fill_missing_only=not args.overwrite,
        dedupe_rows=not args.no_dedupe,
    )

    out_bytes = build_enriched_workbook(
        input_path,
        results,
        profile=profile,
        source_filename=input_path.name if input_path else "",
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(out_bytes)

    snap = budget.snapshot()
    needs_call = sum(1 for r in results if r.needs_call)
    print(f"\nSaved enriched workbook to: {output_path}")
    print(
        f"Summary: {len(results)} processed | {len(results) - needs_call} complete | "
        f"{needs_call} need action | Cost ~${snap['total_cost_usd']:.4f} | Credits: {snap['total_credits']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
