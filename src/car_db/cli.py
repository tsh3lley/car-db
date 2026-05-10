from __future__ import annotations

import itertools
import logging
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from pathlib import Path
from urllib.parse import urlparse

import click
from dateutil.relativedelta import relativedelta

from . import db as dbmod
from . import estimator as est
from .config import ModelConfig, find_model
from .db import Listing, open_db
from .fetch import Fetcher
from .sources import bringatrailer
from .sources.base import ListingRef

REPO_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = REPO_ROOT / "data"
DB_PATH = DATA_DIR / "listings.db"
CACHE_DIR = DATA_DIR / "cache"

SOURCES = {bringatrailer.NAME: bringatrailer}
DEFAULT_WORKERS = 8


def _setup_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


@click.group()
@click.option("-v", "--verbose", is_flag=True, help="Enable debug logging.")
def main(verbose: bool) -> None:
    _setup_logging(verbose)


@main.command()
@click.argument("model_id")
@click.option("--limit", type=int, default=None, help="Stop after N listings (per source).")
@click.option("--source", "only_source", default=None, help="Only run a specific source.")
@click.option("--workers", type=int, default=DEFAULT_WORKERS, help="Parallel fetch workers per source.")
def scrape(model_id: str, limit: int | None, only_source: str | None, workers: int) -> None:
    """Discover + fetch + extract listings for a model and upsert into the DB."""
    model = find_model(REPO_ROOT, model_id)
    with open_db(DB_PATH) as conn:
        dbmod.upsert_model(conn, model.id, model.name, model.year_min, model.year_max)

        for source_cfg in model.sources:
            if only_source and source_cfg.source != only_source:
                continue
            module = SOURCES.get(source_cfg.source)
            if module is None:
                click.echo(f"Unknown source: {source_cfg.source}", err=True)
                continue

            click.echo(f"[{source_cfg.source}] discovering listings for {model.id}...")
            with Fetcher(source_cfg.source, CACHE_DIR) as fetcher:
                refs_iter = module.discover(model, source_cfg, fetcher)
                if limit is not None:
                    refs_iter = itertools.islice(refs_iter, limit)
                refs = list(refs_iter)
                total = len(refs)
                click.echo(f"[{source_cfg.source}] fetching {total} listings with {workers} workers...")

                def fetch_and_extract(ref):
                    html, _, fetched_at = fetcher.get_html(ref.source_url)
                    return ref, module.extract(ref, html, model.id), fetched_at

                count = 0
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    futures = [pool.submit(fetch_and_extract, ref) for ref in refs]
                    for fut in as_completed(futures):
                        try:
                            _ref, listing, fetched_at = fut.result()
                        except Exception as exc:  # noqa: BLE001 - network/HTML failures
                            click.echo(f"  ! fetch failed: {exc}", err=True)
                            continue
                        dbmod.upsert_listing(conn, listing, fetched_at=fetched_at)
                        count += 1
                        if count % 25 == 0:
                            conn.commit()
                            click.echo(f"  …{count}/{total} listings")
                click.echo(f"[{source_cfg.source}] upserted {count} listings.")


@main.command()
@click.argument("model_id")
@click.option("--source", "only_source", default=None)
def rescrape(model_id: str, only_source: str | None) -> None:
    """Re-extract from cached HTML without re-fetching."""
    model = find_model(REPO_ROOT, model_id)
    with open_db(DB_PATH) as conn:
        for source_cfg in model.sources:
            if only_source and source_cfg.source != only_source:
                continue
            module = SOURCES.get(source_cfg.source)
            if module is None:
                continue
            click.echo(f"[{source_cfg.source}] re-extracting from cache...")
            with Fetcher(source_cfg.source, CACHE_DIR) as fetcher:
                count = 0
                for ref in module.discover(model, source_cfg, fetcher):
                    cache_path = fetcher._cache_path(ref.source_url)
                    if not cache_path.exists():
                        continue
                    html = cache_path.read_text(encoding="utf-8")
                    listing = module.extract(ref, html, model.id)
                    dbmod.upsert_listing(conn, listing)
                    count += 1
                click.echo(f"[{source_cfg.source}] re-extracted {count} listings.")


@main.command()
@click.argument("listing_url", required=False)
@click.option("--id", "row_id", type=int, default=None, help="Use a DB row as the input instead of fetching a URL.")
@click.option("--model-id", default=None, help="Override model auto-detection.")
@click.option("--months", type=int, default=12, help="Limit comps to those ended in the last N months. 0 = no limit.")
def estimate(listing_url: str | None, row_id: int | None, model_id: str | None, months: int) -> None:
    """Compare an input listing to model comps. Pass either a URL or --id N."""
    if (listing_url is None) == (row_id is None):
        click.echo("Provide either a listing URL or --id N (not both).", err=True)
        sys.exit(2)

    if row_id is not None:
        target, target_model_id, exclude_id = _load_target_from_db(row_id, model_id)
    else:
        target, target_model_id = _load_target_from_url(listing_url, model_id)
        exclude_id = None

    since = None
    if months > 0:
        since = (date.today() - relativedelta(months=months)).isoformat()

    with open_db(DB_PATH) as conn:
        rows = est.comp_listings(conn, target_model_id, exclude_id=exclude_id, since=since)

    if not rows:
        msg = f"No comp listings in DB for {target_model_id}"
        if since:
            msg += f" within the last {months} months — try a larger --months value"
        click.echo(msg + ".", err=True)
        sys.exit(1)

    prices = [float(r["price"]) for r in rows if r["price"] is not None]
    stats_all = est.basic_stats(prices)
    estimate_result = est.estimate_log_price(rows, target.year, target.mileage)
    comps = est.closest_comps(rows, target.year, target.mileage, k=5)

    _print_report(target, rows, stats_all, estimate_result, comps, window_months=months)


def _load_target_from_url(listing_url: str, model_id: str | None) -> tuple[Listing, str]:
    source_name = _detect_source(listing_url)
    if source_name is None:
        click.echo(f"Couldn't detect source from URL: {listing_url}", err=True)
        sys.exit(2)
    module = SOURCES[source_name]
    target_model = _resolve_model_for_url(model_id, listing_url)
    if target_model is None:
        click.echo("Provide --model-id (auto-detection by URL not implemented).", err=True)
        sys.exit(2)
    with Fetcher(source_name, CACHE_DIR) as fetcher:
        html, _, _ = fetcher.get_html(listing_url)
    ref = ListingRef(source_url=listing_url)
    return module.extract(ref, html, target_model.id), target_model.id


def _load_target_from_db(row_id: int, model_id_override: str | None) -> tuple[Listing, str, int]:
    with open_db(DB_PATH) as conn:
        row = conn.execute("SELECT * FROM listings WHERE id = ?", (row_id,)).fetchone()
    if row is None:
        click.echo(f"No listing with id={row_id}.", err=True)
        sys.exit(1)
    target = Listing(
        model_id=row["model_id"],
        source=row["source"],
        source_url=row["source_url"],
        title=row["title"],
        year=row["year"],
        mileage=row["mileage"],
        exterior_color=row["exterior_color"],
        interior_color=row["interior_color"],
        transmission=row["transmission"],
        engine=row["engine"],
        drivetrain=row["drivetrain"],
        vin=row["vin"],
        price=row["price"],
        sold=bool(row["sold"]) if row["sold"] is not None else None,
        ended_at=row["ended_at"],
        location=row["location"],
        city=row["city"],
        region=row["region"],
        carfax=row["carfax"],
        maintenance_history=row["maintenance_history"],
        listing_type=row["listing_type"],
        notes=row["notes"],
    )
    return target, model_id_override or row["model_id"], row_id


@main.command()
@click.argument("model_id")
@click.option("--limit", type=int, default=20)
def show(model_id: str, limit: int) -> None:
    """Dump recent listings for a model."""
    with open_db(DB_PATH) as conn:
        rows = dbmod.listings_for_model(conn, model_id)
    click.echo(f"{len(rows)} listings for {model_id} (showing first {limit}):")
    click.echo(
        f"{'ENDED':<12}{'YEAR':<6}{'MILES':>8}  {'PRICE':>8}  {'TYPE':<17}TRANS  "
        f"{'CARFAX':<10}{'MAINT':<14}{'CITY':<18}COLOR"
    )
    for r in rows[:limit]:
        click.echo(
            f"{(r['ended_at'] or ''):<12}{(r['year'] or ''):<6}"
            f"{(r['mileage'] or 0):>8}  ${(r['price'] or 0):>7,}  "
            f"{(r['listing_type'] or 'unknown'):<17}"
            f"{(r['transmission'] or '—'):<7}"
            f"{(r['carfax'] or ''):<10}{(r['maintenance_history'] or ''):<14}"
            f"{(r['city'] or '')[:17]:<18}{r['exterior_color'] or ''}"
        )


# --- helpers ----------------------------------------------------------------

def _detect_source(url: str) -> str | None:
    host = (urlparse(url).hostname or "").lower()
    if "bringatrailer" in host:
        return bringatrailer.NAME
    return None


def _resolve_model_for_url(model_id: str | None, url: str) -> ModelConfig | None:
    if model_id:
        return find_model(REPO_ROOT, model_id)
    # v1: only one model. Pick it if there's a single model directory.
    models_dir = REPO_ROOT / "models"
    candidates = [p for p in models_dir.iterdir() if (p / "model.yaml").exists()] if models_dir.exists() else []
    if len(candidates) == 1:
        return find_model(REPO_ROOT, candidates[0].name)
    return None


def _fmt_money(v: float | None) -> str:
    return f"${v:,.0f}" if v is not None else "—"


def _print_report(
    target: Listing,
    rows,
    stats: est.Stats,
    estimate: est.Estimate | None,
    comps,
    window_months: int = 0,
) -> None:
    click.echo()
    click.echo(f"Input: {target.title or target.source_url}")
    click.echo(
        f"  year={target.year}  mileage={target.mileage}  "
        f"transmission={target.transmission}  color={target.exterior_color}"
    )
    if target.price is not None:
        click.echo(
            f"  current price: {_fmt_money(target.price)}"
            f"{' (' + target.listing_type + ')' if target.listing_type else ''}"
        )

    if estimate is not None:
        lo50, hi50 = estimate.interval_50
        lo80, hi80 = estimate.interval_80
        click.echo()
        click.echo(
            f"Likely price: {_fmt_money(lo50)} – {_fmt_money(hi50)} "
            f"(50% CI; point {_fmt_money(estimate.point)}, n={estimate.n})"
        )

    click.echo()
    type_counts: dict[str, int] = {}
    for r in rows:
        type_counts[r["listing_type"] or "unknown"] = type_counts.get(r["listing_type"] or "unknown", 0) + 1
    type_summary = ", ".join(f"{t}={n}" for t, n in sorted(type_counts.items()))
    window_label = f"last {window_months} months" if window_months > 0 else "all-time"
    click.echo(f"Comps ({window_label}, {stats.count} rows — {type_summary}):")
    click.echo(
        f"  median={_fmt_money(stats.median)}  p25={_fmt_money(stats.p25)}  "
        f"p75={_fmt_money(stats.p75)}  mean={_fmt_money(stats.mean)}  "
        f"min={_fmt_money(stats.min)}  max={_fmt_money(stats.max)}"
    )
    if estimate is not None:
        lo50, hi50 = estimate.interval_50
        lo80, hi80 = estimate.interval_80
        click.echo()
        click.echo(f"Regression (log-price ~ year + mileage, n={estimate.n}):")
        click.echo(f"  point: {_fmt_money(estimate.point)}")
        click.echo(f"  50% interval: {_fmt_money(lo50)} – {_fmt_money(hi50)}")
        click.echo(f"  80% interval: {_fmt_money(lo80)} – {_fmt_money(hi80)}")
    click.echo()
    click.echo("Closest 5 comps:")
    click.echo(f"  {'ENDED':<12}{'YEAR':<6}{'MILES':>8}  {'PRICE':>8}  {'TYPE':<17}COLOR")
    for c in comps:
        click.echo(
            f"  {(c['ended_at'] or ''):<12}{(c['year'] or ''):<6}"
            f"{(c['mileage'] or 0):>8}  ${(c['price'] or 0):>7,}  "
            f"{(c['listing_type'] or 'unknown'):<17}"
            f"{c['exterior_color'] or ''}"
        )


if __name__ == "__main__":
    main()
