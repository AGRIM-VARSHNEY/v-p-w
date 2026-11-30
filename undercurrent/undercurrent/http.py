"""HTTP fetching with provenance. Every byte that enters the pipeline passes through here."""

from __future__ import annotations

import hashlib
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from datetime import datetime, timezone

USER_AGENT = "undercurrent/0.1 (open-data research client)"

# Minimum seconds between requests to the same host. Comtrade's public preview
# endpoint answers HTTP 429 when called faster than a few seconds apart.
HOST_MIN_INTERVAL = {
    "comtradeapi.un.org": 4.0,
    "api.imf.org": 1.0,
    "stats.bis.org": 1.0,
    "www.federalreserve.gov": 0.5,
}

_RETRYABLE = {429, 500, 502, 503, 504}
_last_hit: dict[str, float] = {}


class FetchError(RuntimeError):
    """A source could not be fetched. Never caught and replaced with made-up data."""


@dataclass(frozen=True)
class FetchRecord:
    """What was asked for, what came back, and when."""

    url: str
    final_url: str
    status: int
    retrieved_at: str
    sha256: str
    bytes: int
    content_type: str | None
    cached_at: str | None = None  # set when this response was served from the local cache, not re-fetched

    def to_dict(self) -> dict:
        return asdict(self)


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def build_url(base: str, params: dict | None = None) -> str:
    if not params:
        return base
    # Keep filter punctuation readable in the provenance URL; brackets must stay
    # percent-encoded (the IMF API rejects raw '[' and ']').
    return f"{base}?{urllib.parse.urlencode(params, safe=':,*()$')}"


def _throttle(host: str) -> None:
    gap = HOST_MIN_INTERVAL.get(host)
    if not gap:
        return
    wait = _last_hit.get(host, 0.0) + gap - time.monotonic()
    if wait > 0:
        time.sleep(wait)


def fetch(
    url: str,
    *,
    params: dict | None = None,
    headers: dict | None = None,
    timeout: float = 120,
    retries: int = 4,
) -> tuple[bytes, FetchRecord]:
    """GET a URL and return its body with a provenance record.

    Retries only transient failures (timeouts, 429, 5xx). Raises FetchError otherwise.
    """
    full = build_url(url, params)
    host = urllib.parse.urlsplit(full).hostname or ""
    hdrs = {"User-Agent": USER_AGENT, **(headers or {})}
    last: Exception | None = None
    for attempt in range(retries):
        _throttle(host)
        req = urllib.request.Request(full, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read()
                _last_hit[host] = time.monotonic()
                return body, FetchRecord(
                    url=full,
                    final_url=resp.geturl(),
                    status=resp.status,
                    retrieved_at=utc_now(),
                    sha256=hashlib.sha256(body).hexdigest(),
                    bytes=len(body),
                    content_type=resp.headers.get("Content-Type"),
                )
        except urllib.error.HTTPError as exc:
            _last_hit[host] = time.monotonic()
            last = FetchError(f"HTTP {exc.code} from {host} for {full}")
            if exc.code not in _RETRYABLE:
                raise last from exc
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            _last_hit[host] = time.monotonic()
            last = FetchError(f"{type(exc).__name__} from {host}: {exc}")
        time.sleep(min(30, 3 * 2**attempt))
    raise last or FetchError(f"failed to fetch {full}")
