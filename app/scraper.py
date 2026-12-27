"""Fetch results pages (eepro.com, scoring.dance) with a simple on-disk cache.

Result pages are effectively immutable once an event is over, so past-year
pages get a long TTL; current-year pages a short one (events post results
incrementally over a weekend).
"""

import os
import re
import tempfile
import threading
import time
from datetime import date
from pathlib import Path

import httpx

BASE_URL = "https://eepro.com/results"

# On Vercel the project filesystem is read-only; /tmp survives across warm
# invocations, which is all this cache needs (it's an optimization — the CDN
# caches whole API responses above it).
if os.environ.get("VERCEL"):
    CACHE_DIR = Path(tempfile.gettempdir()) / "sugar-push-stats-cache"
else:
    CACHE_DIR = Path(__file__).resolve().parent.parent / "data" / "cache"

SHORT_TTL = 60 * 30  # 30 min, current-year pages
LONG_TTL = 60 * 60 * 24 * 30  # 30 days, past-year pages


class FetchError(Exception):
    pass


# Year-wide fan-outs can ask for dozens of pages at once; cap how many we have
# in flight so we stay a polite client.
_in_flight = threading.BoundedSemaphore(8)


def _cache_path(url_path: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", url_path.strip("/"))
    return CACHE_DIR / f"{safe}.html"


def _write_cache(path: Path, text: str) -> None:
    # Write-then-rename so a concurrent request never reads a partial page.
    tmp = path.with_name(f"{path.name}.{os.getpid()}-{threading.get_ident()}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    except OSError:  # e.g. Windows refuses while another thread is reading
        tmp.unlink(missing_ok=True)


def fetch(url_path: str, year: int, *, base: str = BASE_URL, cache_prefix: str = "",
          settled: bool = False) -> str:
    """Fetch a path relative to `base`, e.g. "2026/" or "asdc2026/jjfinals.html".

    `settled` marks a page that won't change any more even though it belongs to
    the current year, so it gets the long TTL.
    """
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cached = _cache_path(cache_prefix + url_path)
    ttl = SHORT_TTL if year >= date.today().year and not settled else LONG_TTL
    if cached.exists() and (time.time() - cached.stat().st_mtime) < ttl:
        return cached.read_text(encoding="utf-8", errors="replace")

    url = f"{base}/{url_path}"
    try:
        with _in_flight:
            resp = httpx.get(url, timeout=20, follow_redirects=True)
    except httpx.HTTPError as e:
        if cached.exists():  # stale cache beats a network error
            return cached.read_text(encoding="utf-8", errors="replace")
        raise FetchError(f"Could not reach {url}: {e}") from e
    if resp.status_code != 200:
        raise FetchError(f"{url} returned HTTP {resp.status_code}")
    _write_cache(cached, resp.text)
    return resp.text
