from __future__ import annotations

import logging
import re
from enum import StrEnum

log = logging.getLogger(__name__)


class Carfax(StrEnum):
    CLEAN = "clean"
    MINOR_DAMAGE = "minor_damage"
    MAJOR_DAMAGE = "major_damage"
    BRANDED_TITLE = "branded_title"
    UNKNOWN = "unknown"


class MaintenanceHistory(StrEnum):
    COMPREHENSIVE = "comprehensive"
    PARTIAL = "partial"
    RECENT = "recent"
    NONE = "none"
    UNKNOWN = "unknown"


class ListingType(StrEnum):
    """How a price datapoint was generated. Auction-sold is the gold standard;
    dealer/private asking is a noisier signal but still useful as a comp."""

    AUCTION_SOLD = "auction_sold"
    AUCTION_NO_SALE = "auction_no_sale"
    AUCTION_ACTIVE = "auction_active"
    DEALER_ASKING = "dealer_asking"
    DEALER_SOLD = "dealer_sold"
    PRIVATE_ASKING = "private_asking"
    PRIVATE_SOLD = "private_sold"
    UNKNOWN = "unknown"


# The set of listing_type values that count as "comps" by default in the
# estimator. Auction-sold is the gold standard; dealer-asking is included
# as a noisy ceiling. Auction no-sales and private/dealer asking-only
# rows are excluded — change here to widen.
COMP_LISTING_TYPES: tuple[str, ...] = (
    ListingType.AUCTION_SOLD.value,
    ListingType.DEALER_SOLD.value,
    ListingType.PRIVATE_SOLD.value,
    ListingType.DEALER_ASKING.value,
)


TRANSMISSION_RE = re.compile(r"^([1-9]\d?)([ma])$")

_GEAR_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
}
_AUTO_TOKENS = ("automatic", "auto", "tiptronic", "cvt", "dct", "pdk", "dual-clutch", "dual clutch")
_MANUAL_TOKENS = ("manual", "smg", "sequential", "stick")
_GEARS_DIGIT_RE = re.compile(r"\b(\d{1,2})[- ]?speed\b", re.IGNORECASE)


_DASH_TRANS = str.maketrans({"‐": "-", "‑": "-", "‒": "-", "–": "-", "—": "-"})


def normalize_transmission(raw: str | None) -> str | None:
    """Normalize a freeform transmission phrase to `<gears><m|a>` (e.g. `6m`, `8a`).

    Returns None when the phrase doesn't yield both a gear count and a type.
    """
    if not raw:
        return None
    s = raw.translate(_DASH_TRANS).strip().lower()
    if TRANSMISSION_RE.match(s):
        return s

    gears: int | None = None
    if m := _GEARS_DIGIT_RE.search(s):
        gears = int(m.group(1))
    else:
        for word, n in _GEAR_WORDS.items():
            if re.search(rf"\b{word}[- ]?speed\b", s):
                gears = n
                break

    kind: str | None = None
    if any(tok in s for tok in _MANUAL_TOKENS):
        kind = "m"
    elif any(tok in s for tok in _AUTO_TOKENS):
        kind = "a"

    if gears is None or kind is None:
        log.debug("transmission unparseable: %r", raw)
        return None
    return f"{gears}{kind}"


_LOCATION_RE = re.compile(
    r"""
    ^\s*
    (?P<city>[^,]+?)
    \s*,\s*
    (?P<region>[^,\d]+?)
    (?:\s+\d{4,}.*)?
    \s*$
    """,
    re.VERBOSE,
)


def split_location(raw: str | None) -> tuple[str | None, str | None]:
    """Split "City, Region [zip]" into (city, region). Returns (None, None) on no match."""
    if not raw:
        return None, None
    m = _LOCATION_RE.match(raw)
    if not m:
        return None, None
    return m.group("city").strip(), m.group("region").strip()


def coerce_carfax(value: str | None) -> str:
    return _coerce_enum(value, Carfax, Carfax.UNKNOWN)


def coerce_maintenance(value: str | None) -> str:
    return _coerce_enum(value, MaintenanceHistory, MaintenanceHistory.UNKNOWN)


def coerce_listing_type(value: str | None) -> str:
    return _coerce_enum(value, ListingType, ListingType.UNKNOWN)


def _coerce_enum(value: str | None, enum_cls: type[StrEnum], default: StrEnum) -> str:
    if value is None or value == "":
        return default.value
    canonical = value.strip().lower().replace(" ", "_").replace("-", "_")
    try:
        return enum_cls(canonical).value
    except ValueError:
        log.warning("invalid %s value %r — coercing to %s", enum_cls.__name__, value, default.value)
        return default.value
