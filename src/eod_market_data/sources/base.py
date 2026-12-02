"""Unified PullSource protocol, instance-scoped rate limiter, and stdlib HTTPS helper."""

from __future__ import annotations

import gzip
import hashlib
import io
import logging
import time
import urllib.error
import urllib.request
import zipfile
import zlib
from collections import deque
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Literal, Protocol, runtime_checkable

from ..models import (
    Batch,
    ProviderRateLimitError,
    ProviderSchemaError,
    ProviderUnavailableError,
    ValidationError,
)

log = logging.getLogger(__name__)

Granularity = Literal["symbol_range", "venue_date", "symbol_batch"]


@dataclass(frozen=True)
class FetchTarget:
    """Target instrument/series mapping passed into SyncPlanner and PullSource."""

    instrument_id: str
    symbol: str
    mic: str | None = None
    currency: str = ""
    config: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class FetchTask:
    """Single unit of pull work scheduled by SyncPlanner."""

    source_name: str
    targets: tuple[FetchTarget, ...]
    start_date: date
    end_date: date


@runtime_checkable
class PullSource(Protocol):
    """Unified pull-source contract (instance-scoped state, typed errors, returns Batch)."""

    name: str
    basis: str
    granularity: Granularity

    def fetch(self, task: FetchTask) -> Batch: ...


class RateLimiter:
    """Instance-scoped sliding-window rate limiter (no module-level globals)."""

    def __init__(self, max_calls: int, window_seconds: float, *, min_interval: float = 0.0) -> None:
        self.max_calls = max_calls
        self.window_seconds = window_seconds
        self.min_interval = min_interval
        self._timestamps: deque[float] = deque()

    def wait(self, *, sleep=time.sleep, monotonic=time.monotonic) -> None:
        now = monotonic()
        if self.min_interval > 0 and self._timestamps:
            elapsed = now - self._timestamps[-1]
            if elapsed < self.min_interval:
                sleep(self.min_interval - elapsed)
                now = monotonic()
        while self._timestamps and now - self._timestamps[0] >= self.window_seconds:
            self._timestamps.popleft()
        if len(self._timestamps) >= self.max_calls:
            sleep_for = self.window_seconds - (now - self._timestamps[0]) + 0.1
            if sleep_for > 0:
                sleep(sleep_for)
            now = monotonic()
        self._timestamps.append(now)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def unzip_single_text(raw: bytes, *, max_bytes: int = 64 * 1024 * 1024, encoding: str = "utf-8-sig") -> str:
    """Safely extract the first non-directory payload from a ZIP archive with a strict byte cap."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile as exc:
        raise ProviderSchemaError(f"Invalid ZIP archive: {exc}") from exc
    with zf:
        entries = [info for info in zf.infolist() if not info.is_dir() and not info.filename.startswith("__MACOSX/")]
        if not entries:
            raise ProviderSchemaError("ZIP archive contains no data files")
        entry = entries[0]
        if entry.file_size > max_bytes:
            raise ProviderSchemaError(f"ZIP entry {entry.filename!r} exceeds max_bytes ({max_bytes})")
        try:
            with zf.open(entry) as handle:
                data = handle.read(max_bytes + 1)
        except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError) as exc:
            raise ProviderSchemaError(f"Corrupt or unreadable ZIP entry {entry.filename!r}: {exc}") from exc
        if len(data) > max_bytes:
            raise ProviderSchemaError(f"ZIP entry {entry.filename!r} uncompressed payload exceeds max_bytes")
        return data.decode(encoding, "replace")


def http_get_bytes(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    retries: int = 2,
    timeout: float = 20.0,
    redact_secret: str = "",
) -> bytes:
    """Fetch HTTPS bytes using pure stdlib urllib with typed errors and secret redaction."""
    if not url.startswith("https://"):
        raise ValidationError("HTTP helper requires an https:// URL")
    req_headers = {"User-Agent": "eod-market-data/0.4", "Accept-Encoding": "gzip"}
    if headers:
        req_headers.update(headers)
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=req_headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                if resp.headers.get("Content-Encoding", "").strip().lower() == "gzip":
                    return gzip.decompress(raw)
                return raw
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                raise ProviderRateLimitError(f"HTTP 429 rate limited on {url.split('?')[0]}") from None
            last_exc = exc
            if attempt < retries and exc.code >= 500:
                time.sleep(1.5 * (attempt + 1))
                continue
            break
        except Exception as exc:
            last_exc = exc
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            break
    msg = str(last_exc)
    if redact_secret:
        msg = msg.replace(redact_secret, "[REDACTED]")
    safe_url = url.split("?")[0]
    raise ProviderUnavailableError(f"GET {safe_url} failed ({type(last_exc).__name__}): {msg}") from None
