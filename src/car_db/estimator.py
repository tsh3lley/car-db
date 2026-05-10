from __future__ import annotations

import math
import sqlite3
from dataclasses import dataclass
from typing import Sequence

import numpy as np

from . import schema


@dataclass
class Stats:
    count: int
    median: float | None
    mean: float | None
    p25: float | None
    p75: float | None
    min: float | None
    max: float | None


@dataclass
class Estimate:
    point: float
    interval_50: tuple[float, float]
    interval_80: tuple[float, float]
    n: int


def _percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    return float(np.percentile(values, q))


def basic_stats(prices: list[float]) -> Stats:
    if not prices:
        return Stats(0, None, None, None, None, None, None)
    arr = np.array(prices, dtype=float)
    return Stats(
        count=len(prices),
        median=float(np.median(arr)),
        mean=float(np.mean(arr)),
        p25=_percentile(prices, 25),
        p75=_percentile(prices, 75),
        min=float(np.min(arr)),
        max=float(np.max(arr)),
    )


def comp_listings(
    conn: sqlite3.Connection,
    model_id: str,
    listing_types: Sequence[str] = schema.COMP_LISTING_TYPES,
    exclude_id: int | None = None,
    since: str | None = None,
) -> list[sqlite3.Row]:
    """Return rows usable as price comps for the model.

    Filters by `listing_type` rather than `sold` so dealer/private asking-price
    rows can be opted in or out without overwriting their `sold` flag. Pass
    `exclude_id` to drop a specific row (e.g. the target of an estimate-by-id).
    `since` (ISO date) drops rows whose `ended_at` is older than the cutoff;
    rows with NULL `ended_at` (e.g. dealer asks) are kept since they represent
    *current* prices.
    """
    placeholders = ",".join("?" for _ in listing_types)
    sql = f"""
        SELECT * FROM listings
        WHERE model_id = ?
          AND price IS NOT NULL
          AND listing_type IN ({placeholders})
    """
    params: list = [model_id, *listing_types]
    if exclude_id is not None:
        sql += " AND id != ?"
        params.append(exclude_id)
    if since is not None:
        sql += " AND (ended_at IS NULL OR ended_at >= ?)"
        params.append(since)
    cur = conn.execute(sql, params)
    return cur.fetchall()


def estimate_log_price(rows: list[sqlite3.Row], year: int | None, mileage: int | None) -> Estimate | None:
    """OLS on log(price) ~ year + mileage. Returns None if not enough usable rows."""
    if year is None and mileage is None:
        return None

    data: list[tuple[float, float, float]] = []
    for r in rows:
        if r["price"] is None:
            continue
        if year is not None and r["year"] is None:
            continue
        if mileage is not None and r["mileage"] is None:
            continue
        data.append((
            math.log(r["price"]),
            float(r["year"] or 0),
            float(r["mileage"] or 0),
        ))

    if len(data) < 8:
        return None

    y = np.array([d[0] for d in data])
    cols = [np.ones(len(data))]
    target_x = [1.0]
    if year is not None:
        cols.append(np.array([d[1] for d in data]))
        target_x.append(float(year))
    if mileage is not None:
        cols.append(np.array([d[2] for d in data]))
        target_x.append(float(mileage))
    X = np.column_stack(cols)
    target = np.array(target_x)

    coef, residuals, rank, _ = np.linalg.lstsq(X, y, rcond=None)
    predicted_log = float(np.dot(coef, target))
    fitted = X @ coef
    resid = y - fitted
    n, k = X.shape
    if n - k <= 0:
        return None
    sigma2 = float(np.sum(resid**2) / (n - k))
    se = math.sqrt(sigma2)

    point = math.exp(predicted_log)
    z50 = 0.6745
    z80 = 1.2816
    return Estimate(
        point=point,
        interval_50=(math.exp(predicted_log - z50 * se), math.exp(predicted_log + z50 * se)),
        interval_80=(math.exp(predicted_log - z80 * se), math.exp(predicted_log + z80 * se)),
        n=n,
    )


def closest_comps(rows: list[sqlite3.Row], year: int | None, mileage: int | None, k: int = 5) -> list[sqlite3.Row]:
    if year is None and mileage is None:
        return list(rows[:k])

    def distance(r: sqlite3.Row) -> float:
        d = 0.0
        if year is not None and r["year"] is not None:
            d += ((r["year"] - year) / 5.0) ** 2
        if mileage is not None and r["mileage"] is not None:
            d += ((r["mileage"] - mileage) / 30000.0) ** 2
        if (year is not None and r["year"] is None) or (mileage is not None and r["mileage"] is None):
            d += 5.0
        return d

    return sorted(rows, key=distance)[:k]
