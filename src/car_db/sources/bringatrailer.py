from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from typing import Iterable

from bs4 import BeautifulSoup

from .. import schema
from ..config import ModelConfig, SourceConfig
from ..db import Listing
from ..fetch import Fetcher
from .base import ListingRef

log = logging.getLogger(__name__)

NAME = "bringatrailer"
REST_FILTER_URL = "https://bringatrailer.com/wp-json/bringatrailer/1.0/data/listings-filter"
PER_PAGE = 24


def discover(model: ModelConfig, source_cfg: SourceConfig, fetcher: Fetcher) -> Iterable[ListingRef]:
    if not source_cfg.archive_url:
        raise ValueError("bringatrailer source requires archive_url")

    archive_html, _, _ = fetcher.get_html(source_cfg.archive_url)
    keyword_pages = _extract_keyword_pages(archive_html)
    if not keyword_pages:
        raise RuntimeError(f"Could not find keyword_pages on {source_cfg.archive_url}")

    initial = _extract_initial_data(archive_html)
    pages_total = initial["pages_total"] if initial else 1
    seen: set[str] = set()

    log.info("BAT archive %s: keyword_pages=%s pages_total=%s items_total=%s",
             source_cfg.archive_url, keyword_pages, pages_total, initial.get("items_total") if initial else "?")

    exclude = [re.compile(p, re.IGNORECASE) for p in (model.exclude_title_patterns or [])]

    for page in range(1, pages_total + 1):
        items = _items_for_page(initial, page) if (page == 1 and initial) else _fetch_filter_page(fetcher, keyword_pages, page)
        if not items:
            break
        for item in items:
            url = item.get("url")
            title = item.get("title") or ""
            if not url or url in seen:
                continue
            if not _looks_like_vehicle(title):
                log.debug("skip non-vehicle: %s", title)
                continue
            if any(p.search(title) for p in exclude):
                log.debug("excluded by pattern: %s", title)
                continue
            seen.add(url)
            yield ListingRef(
                source_url=url,
                source_listing_id=str(item.get("id")) if item.get("id") is not None else None,
                title=title,
                archive_hint=item,
            )


def _looks_like_vehicle(title: str) -> bool:
    return bool(re.search(r"\b(19|20)\d{2}\b", title or ""))


def extract(ref: ListingRef, html: str, model_id: str) -> Listing:
    soup = BeautifulSoup(html, "lxml")
    hint = ref.archive_hint or {}

    title = hint.get("title") or _text(soup.select_one("h1.post-title"))
    year = _year_from_title(title)

    sold_text = hint.get("sold_text") or ""
    price, sold, ended_iso = _parse_archive_sold_text(sold_text)
    if not ended_iso:
        ts = hint.get("timestamp_end") or hint.get("sold_text_timestamp")
        if ts:
            ended_iso = datetime.fromtimestamp(int(ts), tz=timezone.utc).date().isoformat()
    if price is None:
        price = _parse_int_dollars(_text(soup.select_one(".listing-stats-value strong")))

    detail_status = _detail_status(soup)
    if detail_status is not None and sold is None:
        sold = detail_status

    bid_count = _parse_int(_text(soup.select_one(".number-bids-value")))
    essentials = _parse_essentials(soup)
    listing_id = essentials.get("lot") or (str(hint.get("id")) if hint.get("id") else None) or ref.source_listing_id

    location = essentials.get("location") or hint.get("country")
    city, region = schema.split_location(location)
    reserve_met = _reserve_met(sold, hint, soup)

    bullets = essentials.get("bullets", [])
    excerpt = hint.get("excerpt") or ""
    carfax = _infer_carfax(bullets, excerpt)
    maintenance = _infer_maintenance(bullets, excerpt)
    if sold is True:
        listing_type = schema.ListingType.AUCTION_SOLD.value
    elif sold is False:
        listing_type = schema.ListingType.AUCTION_NO_SALE.value
    else:
        listing_type = schema.ListingType.UNKNOWN.value

    return Listing(
        model_id=model_id,
        source=NAME,
        source_url=ref.source_url,
        source_listing_id=listing_id,
        title=title,
        year=year,
        mileage=essentials.get("mileage"),
        exterior_color=essentials.get("exterior_color"),
        interior_color=essentials.get("interior_color"),
        transmission=schema.normalize_transmission(essentials.get("transmission")),
        engine=essentials.get("engine"),
        drivetrain=essentials.get("drivetrain"),
        vin=essentials.get("vin"),
        price=price,
        sold=sold,
        reserve_met=reserve_met,
        bid_count=bid_count,
        ended_at=ended_iso,
        title_status=None,
        location=location,
        city=city,
        region=region,
        carfax=carfax,
        maintenance_history=maintenance,
        listing_type=listing_type,
        raw={
            "archive_hint": hint,
            "essentials_bullets": bullets,
        },
    )


# --- carfax / maintenance heuristics ----------------------------------------

def _infer_carfax(bullets: list[str], excerpt: str) -> str:
    blob = " ".join(bullets + [excerpt]).lower()
    if any(kw in blob for kw in ("salvage title", "rebuilt title", "branded title", "lemon law")):
        return schema.Carfax.BRANDED_TITLE.value
    if any(kw in blob for kw in ("major accident", "totaled", "frame damage")):
        return schema.Carfax.MAJOR_DAMAGE.value
    if "minor accident" in blob or "fender bender" in blob:
        return schema.Carfax.MINOR_DAMAGE.value
    if "clean carfax" in blob or "clean autocheck" in blob or "no accidents reported" in blob:
        return schema.Carfax.CLEAN.value
    return schema.Carfax.UNKNOWN.value


def _infer_maintenance(bullets: list[str], excerpt: str) -> str:
    blob = " ".join(bullets + [excerpt]).lower()
    if any(kw in blob for kw in ("fully documented", "comprehensive service", "every receipt", "complete service history")):
        return schema.MaintenanceHistory.COMPREHENSIVE.value
    if any(kw in blob for kw in ("sold as-is", "no service records", "no records")):
        return schema.MaintenanceHistory.NONE.value
    if any(kw in blob for kw in ("recent service", "recently serviced")):
        return schema.MaintenanceHistory.RECENT.value
    if any(kw in blob for kw in ("service records", "service history")):
        return schema.MaintenanceHistory.PARTIAL.value
    return schema.MaintenanceHistory.UNKNOWN.value


# --- archive helpers ---------------------------------------------------------

_INITIAL_RE = re.compile(r"auctionsCompletedInitialData\s*=\s*({.*?});", re.DOTALL)


def _extract_initial_data(html: str) -> dict | None:
    m = _INITIAL_RE.search(html)
    if not m:
        return None
    return json.loads(m.group(1))


def _extract_keyword_pages(html: str) -> list[int]:
    initial = _extract_initial_data(html)
    if initial:
        return list(initial.get("base_filter", {}).get("keyword_pages") or [])
    return []


def _items_for_page(initial: dict | None, page: int) -> list[dict]:
    if initial and initial.get("page_current") == page:
        return list(initial.get("items") or [])
    return []


def _fetch_filter_page(fetcher: Fetcher, keyword_pages: list[int], page: int) -> list[dict]:
    from urllib.parse import urlencode

    params: list[tuple[str, str]] = [
        ("page", str(page)),
        ("per_page", str(PER_PAGE)),
        ("get_items", "1"),
        ("get_stats", "0"),
        ("base_filter[items_type]", "model"),
    ]
    for kp in keyword_pages:
        params.append(("base_filter[keyword_pages][]", str(kp)))
    url = f"{REST_FILTER_URL}?{urlencode(params, doseq=True)}"
    body, _, _ = fetcher.get_html(url)
    data = json.loads(body)
    return list(data.get("items") or [])


# --- archive sold_text parsing ----------------------------------------------

_SOLD_RE = re.compile(r"Sold for[^$]*\$([0-9,]+)", re.IGNORECASE)
_BID_RE = re.compile(r"Bid to[^$]*\$([0-9,]+)", re.IGNORECASE)
_DATE_RE = re.compile(r"on\s+(\d{1,2}/\d{1,2}/\d{2,4})", re.IGNORECASE)


def _parse_archive_sold_text(text: str) -> tuple[int | None, bool | None, str | None]:
    if not text:
        return None, None, None
    sold = None
    price = None
    if m := _SOLD_RE.search(text):
        price = int(m.group(1).replace(",", ""))
        sold = True
    elif m := _BID_RE.search(text):
        price = int(m.group(1).replace(",", ""))
        sold = False
    ended_iso: str | None = None
    if m := _DATE_RE.search(text):
        ended_iso = _to_iso_date(m.group(1))
    return price, sold, ended_iso


def _to_iso_date(s: str) -> str | None:
    for fmt in ("%m/%d/%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            continue
    return None


# --- detail page parsing ----------------------------------------------------

def _detail_status(soup: BeautifulSoup) -> bool | None:
    """Infer sold-status from the detail page if archive data is missing."""
    label = _text(soup.select_one("table.listing-stats .listing-stats-label"))
    if not label:
        return None
    label_low = label.lower()
    if "winning bid" in label_low:
        return True
    if "high bid" in label_low or "bid to" in label_low:
        return False
    return None


def _reserve_met(sold: bool | None, hint: dict, soup: BeautifulSoup) -> bool | None:
    if sold is None:
        return None
    if sold:
        return True
    # not sold: if it was a no-reserve auction, that's still 'not reserve met' in a different sense.
    # Leave None for now if no-reserve since the concept doesn't apply.
    if hint.get("noreserve"):
        return None
    return False


_K_MILE_RE = re.compile(r"(\d+(?:\.\d+)?)k\s+mile", re.IGNORECASE)
_PLAIN_MILE_RE = re.compile(r"([\d,]{3,})\s+mile", re.IGNORECASE)
_ENGINE_RE = re.compile(r"\d(?:\.\d)?-?\s?[Ll]iter\s+\S+|inline-?\d|flat-?\d|\b[VI]\d{1,2}\b")


def _parse_essentials(soup: BeautifulSoup) -> dict:
    out: dict = {"bullets": []}
    essentials = soup.select_one("div.essentials")
    if not essentials:
        return out

    # Lot number
    lot_strong = essentials.find(lambda t: t.name == "strong" and "Lot" in t.get_text(strip=True))
    if lot_strong:
        sib = lot_strong.next_sibling
        if sib:
            m = re.search(r"#?\s*(\d+)", str(sib))
            if m:
                out["lot"] = m.group(1)

    # Location
    loc_strong = essentials.find(lambda t: t.name == "strong" and t.get_text(strip=True) == "Location")
    if loc_strong:
        link = loc_strong.find_next("a")
        if link:
            out["location"] = link.get_text(strip=True)

    # The "Listing Details" block has a UL of bullets with the meaty info.
    details_strong = essentials.find(lambda t: t.name == "strong" and t.get_text(strip=True) == "Listing Details")
    if details_strong:
        ul = details_strong.find_next("ul")
        if ul:
            bullets = [li.get_text(" ", strip=True) for li in ul.find_all("li")]
            out["bullets"] = bullets
            for b in bullets:
                _classify_bullet(b, out)
            # VIN can also be in a Google search link
            vin_link = ul.find("a", href=re.compile(r"google\.com/search"))
            if vin_link and "vin" not in out:
                out["vin"] = vin_link.get_text(strip=True)
    return out


def _classify_bullet(b: str, out: dict) -> None:
    s = b.strip()
    low = s.lower()

    if low.startswith("chassis"):
        m = re.search(r":\s*([A-HJ-NPR-Z0-9]+)", s, re.IGNORECASE)
        if m:
            out["vin"] = m.group(1).upper()
        return

    if "mile" in low and "mileage" not in out:
        if m := _K_MILE_RE.search(s):
            out["mileage"] = int(float(m.group(1)) * 1000)
        elif m := _PLAIN_MILE_RE.search(s):
            out["mileage"] = int(m.group(1).replace(",", ""))
        return

    if "transmission" in low and "transmission" not in out:
        out["transmission"] = s
        return

    if low.endswith("paint") or low.endswith("paintwork") and "exterior_color" not in out:
        out["exterior_color"] = re.sub(r"\s+paint(work)?\s*$", "", s, flags=re.IGNORECASE).strip()
        return

    if ("leather" in low or "cloth" in low or "vinyl" in low or "alcantara" in low) and "interior_color" not in out:
        out["interior_color"] = s
        return

    if "engine" not in out and (m := _ENGINE_RE.search(s)):
        out["engine"] = m.group(0)
        return

    if "drivetrain" not in out and ("rear-wheel" in low or "all-wheel" in low or "four-wheel" in low or "front-wheel" in low):
        out["drivetrain"] = s


def _year_from_title(title: str | None) -> int | None:
    if not title:
        return None
    m = re.search(r"\b(19|20)\d{2}\b", title)
    return int(m.group(0)) if m else None


def _text(node) -> str | None:
    if node is None:
        return None
    s = node.get_text(" ", strip=True)
    return s or None


def _parse_int(s: str | None) -> int | None:
    if not s:
        return None
    digits = re.sub(r"[^\d]", "", s)
    return int(digits) if digits else None


def _parse_int_dollars(s: str | None) -> int | None:
    if not s:
        return None
    m = re.search(r"\$([\d,]+)", s)
    if m:
        return int(m.group(1).replace(",", ""))
    return None
