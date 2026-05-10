from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from . import schema

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS models (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    year_min    INTEGER,
    year_max    INTEGER
);

CREATE TABLE IF NOT EXISTS listings (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    model_id        TEXT NOT NULL REFERENCES models(id),
    source          TEXT NOT NULL,
    source_url      TEXT NOT NULL UNIQUE,
    source_listing_id TEXT,
    title           TEXT,
    year            INTEGER,
    mileage         INTEGER,
    exterior_color  TEXT,
    interior_color  TEXT,
    transmission    TEXT,
    engine          TEXT,
    drivetrain      TEXT,
    vin             TEXT,
    price           INTEGER,
    sold            INTEGER,
    reserve_met     INTEGER,
    bid_count       INTEGER,
    ended_at        TEXT,
    title_status    TEXT,
    location        TEXT,
    city            TEXT,
    region          TEXT,
    carfax          TEXT,
    maintenance_history TEXT,
    listing_type    TEXT,
    notes           TEXT,
    raw_json        TEXT,
    fetched_at      TEXT,
    scraped_at      TEXT
);

CREATE INDEX IF NOT EXISTS idx_listings_model    ON listings(model_id);
CREATE INDEX IF NOT EXISTS idx_listings_ended    ON listings(ended_at);
CREATE INDEX IF NOT EXISTS idx_listings_year     ON listings(year);
CREATE INDEX IF NOT EXISTS idx_listings_mileage  ON listings(mileage);
CREATE INDEX IF NOT EXISTS idx_listings_price    ON listings(price);
"""


@dataclass
class Listing:
    model_id: str
    source: str
    source_url: str
    source_listing_id: str | None = None
    title: str | None = None
    year: int | None = None
    mileage: int | None = None
    exterior_color: str | None = None
    interior_color: str | None = None
    transmission: str | None = None
    engine: str | None = None
    drivetrain: str | None = None
    vin: str | None = None
    price: int | None = None
    sold: bool | None = None
    reserve_met: bool | None = None
    bid_count: int | None = None
    ended_at: str | None = None
    title_status: str | None = None
    location: str | None = None
    city: str | None = None
    region: str | None = None
    carfax: str | None = None
    maintenance_history: str | None = None
    listing_type: str | None = None
    notes: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


_ADDED_COLUMNS: list[tuple[str, str]] = [
    ("city", "TEXT"),
    ("region", "TEXT"),
    ("carfax", "TEXT"),
    ("maintenance_history", "TEXT"),
    ("listing_type", "TEXT"),
    ("notes", "TEXT"),
]


def _apply_migrations(conn: sqlite3.Connection) -> None:
    """Idempotently add columns introduced after the original CREATE TABLE."""
    for name, ddl in _ADDED_COLUMNS:
        try:
            conn.execute(f"ALTER TABLE listings ADD COLUMN {name} {ddl}")
        except sqlite3.OperationalError as exc:
            if "duplicate column name" not in str(exc).lower():
                raise


def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    _apply_migrations(conn)
    return conn


@contextmanager
def open_db(db_path: Path) -> Iterator[sqlite3.Connection]:
    conn = connect(db_path)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def upsert_model(conn: sqlite3.Connection, model_id: str, name: str, year_min: int | None, year_max: int | None) -> None:
    conn.execute(
        """
        INSERT INTO models (id, name, year_min, year_max)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET name=excluded.name, year_min=excluded.year_min, year_max=excluded.year_max
        """,
        (model_id, name, year_min, year_max),
    )


def upsert_listing(conn: sqlite3.Connection, listing: Listing, fetched_at: str | None = None) -> None:
    payload = asdict(listing)
    raw = payload.pop("raw") or {}
    payload["raw_json"] = json.dumps(raw, default=str)
    payload["sold"] = None if listing.sold is None else int(bool(listing.sold))
    payload["reserve_met"] = None if listing.reserve_met is None else int(bool(listing.reserve_met))
    payload["transmission"] = schema.normalize_transmission(listing.transmission)
    payload["carfax"] = schema.coerce_carfax(listing.carfax)
    payload["maintenance_history"] = schema.coerce_maintenance(listing.maintenance_history)
    payload["listing_type"] = schema.coerce_listing_type(listing.listing_type)
    payload["fetched_at"] = fetched_at or _now()
    payload["scraped_at"] = _now()

    columns = list(payload.keys())
    placeholders = ", ".join("?" for _ in columns)
    updates = ", ".join(f"{c}=excluded.{c}" for c in columns if c != "source_url")
    sql = (
        f"INSERT INTO listings ({', '.join(columns)}) VALUES ({placeholders}) "
        f"ON CONFLICT(source_url) DO UPDATE SET {updates}"
    )
    conn.execute(sql, [payload[c] for c in columns])


def listings_for_model(conn: sqlite3.Connection, model_id: str) -> list[sqlite3.Row]:
    cur = conn.execute(
        "SELECT * FROM listings WHERE model_id = ? ORDER BY ended_at DESC",
        (model_id,),
    )
    return cur.fetchall()
