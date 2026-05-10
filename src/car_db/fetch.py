from __future__ import annotations

import hashlib
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import httpx

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


class Fetcher:
    def __init__(self, source: str, cache_dir: Path, delay_seconds: float = 1.0, timeout: float = 30.0):
        self.source = source
        self.cache_dir = cache_dir / source
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.delay = delay_seconds
        self._tlocal = threading.local()
        self._client = httpx.Client(
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            },
            timeout=timeout,
            follow_redirects=True,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "Fetcher":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _cache_path(self, url: str, *, suffix: str = ".html") -> Path:
        parsed = urlparse(url)
        slug_seed = f"{parsed.path}?{parsed.query}".strip("/?")
        digest = hashlib.sha1(url.encode("utf-8")).hexdigest()[:10]
        safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in slug_seed)[:120] or "index"
        return self.cache_dir / f"{safe}.{digest}{suffix}"

    def _respect_rate_limit(self) -> None:
        last = getattr(self._tlocal, "last_fetch_at", 0.0)
        elapsed = time.monotonic() - last
        if elapsed < self.delay:
            time.sleep(self.delay - elapsed)
        self._tlocal.last_fetch_at = time.monotonic()

    def get_html(self, url: str, *, force_refresh: bool = False) -> tuple[str, Path, str]:
        cache_path = self._cache_path(url, suffix=".html")
        if not force_refresh and cache_path.exists():
            return cache_path.read_text(encoding="utf-8"), cache_path, _file_mtime_iso(cache_path)
        self._respect_rate_limit()
        resp = self._client.get(url)
        resp.raise_for_status()
        cache_path.write_text(resp.text, encoding="utf-8")
        return resp.text, cache_path, datetime.now(timezone.utc).isoformat(timespec="seconds")


def _file_mtime_iso(path: Path) -> str:
    return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat(timespec="seconds")
