from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Protocol

from ..config import ModelConfig, SourceConfig
from ..db import Listing
from ..fetch import Fetcher


@dataclass
class ListingRef:
    source_url: str
    source_listing_id: str | None = None
    title: str | None = None
    archive_hint: dict | None = None


class Source(Protocol):
    name: str

    def discover(self, model: ModelConfig, source_cfg: SourceConfig, fetcher: Fetcher) -> Iterable[ListingRef]: ...

    def extract(self, ref: ListingRef, html: str, model_id: str) -> Listing: ...
