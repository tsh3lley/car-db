# car-db

A local car-pricing database. You point it at a model (e.g. the 1999–2003 BMW E39 M5), it scrapes Bring a Trailer's archive of sold auctions, normalizes the data into a controlled vocabulary, and gives you stats + a regression-based estimate when you point it at a candidate listing URL. Listings from sites without a scraper (CarGurus, etc.) can be added manually and will participate in comps.

## Quick start

```bash
uv sync                                                    # install deps + register `car-db`
uv run car-db scrape bmw-e39-m5-1999-2003                  # populate data/listings.db
uv run car-db estimate https://bringatrailer.com/listing/2003-bmw-m5-237/
uv run car-db estimate --id 2574                           # estimate against an existing DB row
uv run car-db show bmw-e39-m5-1999-2003                    # dump rows
```

> Quote URLs in zsh — `?` and `&` are shell metacharacters. Use single quotes: `'https://…?foo&bar'`.

`scrape` accepts `--limit N` to cap fetches per source and `--workers N` to override the default 8 parallel workers. Default rate limit is 1 s per worker (≈ 8 req/s combined), so ~700 listings finishes in roughly 1.5 minutes.

## How a model is defined

Each model is a folder under `models/` containing a `model.yaml`:

```yaml
id: bmw-e39-m5-1999-2003           # also the directory name
name: BMW E39 M5 (1999-2003)
year_min: 1999
year_max: 2003
sources:
  - source: bringatrailer
    archive_url: https://bringatrailer.com/bmw/e39-m5/
filters:
  exclude_title_patterns: []        # optional regex list, applied to listing titles
```

To add a new model: create the folder, write the YAML, and run `scrape`. The `archive_url` is the model's BaT keyword-pages URL (e.g. `bringatrailer.com/<make>/<model>/`); the scraper extracts the internal `keyword_pages` ID from the embedded archive JSON and uses it for paginated fetches.

## Commands

| Command | What it does |
| --- | --- |
| `car-db scrape <model-id>` | Walks each configured source's archive, fetches every listing detail page (parallelized, default 8 workers, 1 s per-worker rate limit), parses, upserts into SQLite. Idempotent (`source_url` is unique). |
| `car-db rescrape <model-id> [--source X]` | Re-runs extraction against cached HTML only — no network. Use after improving the parser. |
| `car-db estimate <listing-url>` \| `--id N` | Compares an input listing to comps. Pass a URL (auto-fetches, BAT only) **or** `--id N` to use an existing DB row (handy for live auctions or hand-entered rows). The target row is excluded from its own comp set. Add `--months N` to widen/narrow the recency window (default 12; `0` disables the filter). |
| `car-db show <model-id> [--limit N]` | Prints recent rows. |

`-v` on the parent command turns on debug logging.

## Layout

```
car-db/
  models/<id>/model.yaml          # per-model config
  data/
    listings.db                   # SQLite (gitignored if you choose; not currently in .gitignore)
    cache/<source>/*.html         # raw HTML cached per URL
  src/car_db/
    db.py                         # schema, upsert, query helpers
    config.py                     # model.yaml loader
    fetch.py                      # httpx wrapper, on-disk cache, per-source rate limit
    estimator.py                  # stats + OLS
    cli.py                        # Click entrypoints
    sources/
      base.py                     # Source protocol (discover + extract)
      bringatrailer.py
  pyproject.toml
```

## Data model

Listings are stored in one SQLite file (`data/listings.db`), tagged by `model_id`. Per-row columns:

| Column | Notes |
| --- | --- |
| `model_id`, `source`, `source_url` | Identity. `source_url` is `UNIQUE` (idempotent upsert key). |
| `source_listing_id`, `title` | Source-side identifier and full title. |
| `year`, `mileage`, `vin` | Car identity. |
| `exterior_color`, `interior_color`, `engine`, `drivetrain` | Freeform descriptive strings. |
| `transmission` | Format-enforced (see vocab below). |
| `price`, `sold`, `reserve_met`, `bid_count` | Auction outcome fields. |
| `ended_at` | ISO date the auction ended (NULL for active dealer asks). |
| `listing_type` | Categorical (see vocab) — drives which rows count as comps. |
| `location` (raw), `city`, `region` | Free-form raw plus parsed split. |
| `carfax`, `maintenance_history` | Categoricals (see vocab). |
| `notes` | Free-form text for value-affecting context. |
| `raw_json` | Full extracted payload — keeps re-extraction cheap when columns are added later. |
| `fetched_at`, `scraped_at` | Provenance timestamps. |

### Controlled vocabularies

Defined in `src/car_db/schema.py`. `upsert_listing` runs values through these normalizers; bad values warn-log and become `NULL` (or `unknown` for enums) — they never crash a scrape.

- **`transmission`** — format `<gears><m|a>` (e.g. `6m` for 6-speed manual, `8a` for 8-speed automatic). SMG / sequential collapse to `m`; DCT / tiptronic / CVT / PDK collapse to `a`. Unicode dashes (`‐ ‑ ‒ – —`) are normalized before matching.
- **`listing_type`** — describes how the price was generated:
  - `auction_sold` — auction reached reserve and cleared (gold standard for comps).
  - `auction_no_sale` — bidding stopped below reserve. Excluded from comps by default.
  - `auction_active` — auction is currently live; price is the current bid, not final. Excluded from comps; intended as the *target* of `estimate --id`.
  - `dealer_asking` — current dealer asking price. Included as a noisy ceiling.
  - `dealer_sold`, `private_sold` — confirmed non-auction sales (also comps).
  - `private_asking` — private-party listing (not in default comps).
  - `unknown` — withdrawn auctions, ambiguous data, etc. Excluded from comps.

  The default comp set is configured by `schema.COMP_LISTING_TYPES`.
- **`carfax`** — `clean`, `minor_damage`, `major_damage`, `branded_title`, `unknown`.
- **`maintenance_history`** — `comprehensive` (full records), `partial` (some service records), `recent` (only last year or two), `none` (sold as-is / no records), `unknown`.
- **`city`, `region`** — parsed from `location`. `region` is the US state for US listings, country otherwise.
- **`notes`** — free-form text. NULL by default; intended for manual annotation of value-affecting details (e.g. tasteful mods, recent engine work, rare option packages).

The schema also auto-migrates: new columns added in `db.py` are applied via idempotent `ALTER TABLE … ADD COLUMN` on every connect, so existing DBs pick them up without manual intervention.

## How BAT scraping works

1. **Archive**: fetch the model archive page once. It server-renders an `auctionsCompletedInitialData` JSON blob containing the first 24 listings and the model's `keyword_pages` ID.
2. **Pagination**: for pages 2..N, hit the public REST endpoint:
   ```
   GET https://bringatrailer.com/wp-json/bringatrailer/1.0/data/listings-filter
       ?page=2&per_page=24&get_items=1&get_stats=0
       &base_filter[items_type]=model
       &base_filter[keyword_pages][]=<ID>
   ```
   Each page returns 24 items with title, URL, sold/no-sale text, end timestamp, no-reserve flag, and country.
3. **Vehicle filter**: archive results sometimes include parts and accessories. We only keep titles that contain a 4-digit year (1900–2099). Per-model overrides via `filters.exclude_title_patterns` in `model.yaml`.
4. **Detail fetch**: each listing's HTML is fetched and cached to `data/cache/bringatrailer/`. The `BaT Essentials` sidebar is parsed for VIN, mileage, engine, transmission, exterior/interior colors. The archive metadata supplies sold price, sold flag, end date, and bid count.

## Estimator

For a given input listing's `(year, mileage)`:

- Pull rows where `model_id` matches and `listing_type IN schema.COMP_LISTING_TYPES` (default: `auction_sold`, `dealer_sold`, `private_sold`, `dealer_asking`).
- Apply a recency filter (default: last 12 months, configurable via `--months N`; `0` disables it). Rows with NULL `ended_at` (e.g. `dealer_asking`) are kept since they represent *current* prices.
- Compute median, p25, p75, mean, min, max of `price`.
- Fit `log(price) ~ 1 + year + mileage` via OLS (numpy `lstsq`); report point estimate plus 50% (≈±0.67σ) and 80% (≈±1.28σ) intervals using the residual standard error.
- Print the 5 nearest comps using a normalized year/mileage distance.
- The report leads with a punchy "Likely price: $X – $Y (50% CI)" line, then breaks comp counts down by `listing_type` so you can see how much of the dataset is solid auction-sold data vs. noisier asking-price rows.

The regression is intentionally simple. Add transmission, carfax, maintenance, or `listing_type` offsets to `estimator.py` once you have enough data per category to support more variables. To widen the comp window when sample size is too small, pass `--months 24` (or `0` for all-time).

## Adding a new source

1. Create `src/car_db/sources/<name>.py` exposing:
   ```python
   NAME = "<name>"
   def discover(model, source_cfg, fetcher) -> Iterable[ListingRef]: ...
   def extract(ref, html, model_id) -> Listing: ...
   ```
   Set `listing_type` in your `extract()` to one of the values in `schema.ListingType`.
2. Register it in `cli.py`'s `SOURCES` dict.
3. Add a `sources:` entry under any model's `model.yaml` that the new source supports.

The `Fetcher` already handles caching and rate limiting; if a source needs a different fetch strategy (e.g. a TLS-impersonation library or a headless browser), add it in `fetch.py` and keep one cache shape.

## Adding listings manually (no source written)

Some sites (CarGurus, Cars and Bids) aren't scraped yet but you may still want to record specific listings — including live auctions you're considering. Build a `Listing` directly and call `upsert_listing`:

```python
from pathlib import Path
from car_db.db import Listing, upsert_listing, open_db

with open_db(Path("data/listings.db")) as conn:
    # A dealer asking-price comp:
    upsert_listing(conn, Listing(
        model_id="bmw-e39-m5-1999-2003",
        source="cargurus",
        source_url="https://www.cargurus.com/details/441048082",
        year=2003, mileage=61877, price=63414,
        transmission="6-Speed Manual",   # normalized to '6m'
        exterior_color="Le Mans Blue Metallic",
        carfax="clean",
        listing_type="dealer_asking",
        location="West Hollywood, California",
        city="West Hollywood", region="California",
        notes="7 previous owners; reduced from $69,990",
    ))

    # A live auction you're considering — log it as auction_active and run
    # `car-db estimate --id <id>` to compare its current bid to comps:
    upsert_listing(conn, Listing(
        model_id="bmw-e39-m5-1999-2003",
        source="carsandbids",
        source_url="https://carsandbids.com/auctions/3qw8Xnne/2003-bmw-m5",
        year=2003, mileage=109700, price=22250,   # current high bid
        transmission="6-Speed Manual",
        listing_type="auction_active",
        carfax="minor_damage",                     # 3 minor accidents on Carfax
        notes="Live C&B auction; ends 2026-05-14. Mods: Dinan exhaust, B16 coilovers.",
    ))
```

The `source` string just records provenance; it doesn't need a corresponding scraper module. `source_url` is the upsert key, so re-running the same insert updates rather than duplicates. Use `auction_active` for live auctions so they don't pollute the comp set, then evaluate them with `car-db estimate --id N`.

## Out of scope

- Scrapers for Cars and Bids, Edmunds, CarGurus (the architecture supports them; manual entry covers the gap for now).
- Charts or a web UI.
- Anti-bot evasion. BAT serves plain HTML on a polite UA, so none is needed today.
- Migration tooling beyond ad-hoc `ALTER TABLE … ADD COLUMN`. The DB is rebuildable from `data/cache/`, so the lightweight approach is fine.
