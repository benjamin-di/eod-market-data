"""Unified PullSource protocol, instance-scoped rate limiter, and stdlib HTTPS helper."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import logging
import math
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Literal, Protocol, runtime_checkable

from ..models import (
    Batch,
    ProviderNoDataError,
    ProviderRateLimitError,
    ProviderSchemaError,
    ProviderUnavailableError,
    ValidationError,
)

log = logging.getLogger(__name__)


def _package_version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("eod-market-data")
    except PackageNotFoundError:
        return "dev"


Granularity = Literal["symbol_range", "venue_date", "symbol_batch"]

MAX_HTTP_RESPONSE_BYTES = 64 * 1024 * 1024  # 64 MiB streaming response cap
MAX_REDIRECT_HOPS = 5

# Some official hosts (US EIA) reject bare or browser-imitating agents but accept a client that identifies itself.
USER_AGENT = f"eod-market-data/{_package_version()} (+https://github.com/benjamin-di/eod-market-data)"

# (timeout seconds, retries) ceiling for interactive lookups; None means each caller's own values apply.
_HTTP_BUDGET: ContextVar[tuple[float, int] | None] = ContextVar("eod_http_budget", default=None)


@contextmanager
def http_budget(*, timeout: float, retries: int = 0) -> Iterator[None]:
    """Cap per-request timeout and retries for every HTTP call made inside this context."""
    token = _HTTP_BUDGET.set((timeout, retries))
    try:
        yield
    finally:
        _HTTP_BUDGET.reset(token)


class RowAudit:
    """Tell "nothing new" apart from "no longer understood" while parsing one payload.

    Rows outside the window and explicit missing-value markers are understood. Values that are
    neither a number nor such a marker are rejected: a parse that yields nothing because of them is
    a format change, not an unpublished day.
    """

    _MISSING = frozenset({"", "-", ".", "NA", "N/A", "ND", "NAN"})

    def __init__(self) -> None:
        self.understood = 0
        self.rejected = 0

    def number(self, raw: object, *, positive: bool = False) -> float | None:
        """Parse one cell; None means missing or rejected."""
        if raw is None or (isinstance(raw, str) and raw.strip().upper() in self._MISSING):
            self.understood += 1
            return None
        try:
            val = math.nan if isinstance(raw, bool) else float(str(raw).strip().replace(",", ""))
        except ValueError:
            val = math.nan
        if not math.isfinite(val) or (positive and val <= 0):
            self.rejected += 1
            return None
        self.understood += 1
        return val

    def empty_error(self, message: str, *, nothing_sent: bool = False) -> ProviderSchemaError:
        """Error for a parse without observations; `nothing_sent` marks a valid but empty answer."""
        return no_rows_error(message, recognized=nothing_sent or (self.understood > 0 and self.rejected == 0))


def no_rows_error(message: str, *, recognized: bool) -> ProviderSchemaError:
    """Error for an empty parse: "nothing new" when the payload held valid rows, else a format change."""
    return ProviderNoDataError(message) if recognized else ProviderSchemaError(f"{message} (no recognizable rows)")


# Strict HTTPS egress allowlist for official market-data & symbology hosts.
ALLOWED_EGRESS_HOSTS: frozenset[str] = frozenset(
    {
        "api.twelvedata.com",
        "www.alphavantage.co",
        "api.londonstockexchange.com",
        "apidata.londonstockexchange.com",
        "api.nasdaq.com",
        "www.nasdaq.com",
        "www.hkex.com.hk",
        "live.euronext.com",
        "home.treasury.gov",
        "markets.newyorkfed.org",
        "www.bankofcanada.ca",
        "cdn.cboe.com",
        "cdn-api.cboe.com",
        "athens.euronext.com",
        "money.tmx.com",
        "www.stoxx.com",
        "data-api.ecb.europa.eu",
        "stats.bis.org",
        "nsearchives.nseindia.com",
        "www.bseindia.com",
        "bvmf.bmfbovespa.com.br",
        "www.twse.com.tw",
        "www.taifex.com.tw",
        "pddata.dtcc.com",
        "www.cmegroup.com",
        "www.bankofengland.co.uk",
        "www.mof.go.jp",
        "api.hkma.gov.hk",
        "api.riksbank.se",
        "www.imf.org",
        "app-money.tmx.com",
        "api.sgx.com",
        "asx.api.markitdigital.com",
        "www.eia.gov",
        "www.shfe.com.cn",
        "www.ine.cn",
        "www.czce.com.cn",
        "www.worldbank.org",
        "thedocs.worldbank.org",
        "api.openfigi.com",
        "api.live.deutsche-boerse.com",
        "live.deutsche-boerse.com",
        "data-feed.aix.kz",
    }
)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def _validate_https_url(url: str, *, allowed_hosts: frozenset[str] | None = ALLOWED_EGRESS_HOSTS) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        raise ValidationError("HTTP helper requires an https:// URL")
    if parsed.username is not None or parsed.password is not None:
        raise ValidationError("HTTP helper forbids userinfo in URL")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValidationError("HTTP helper requires a valid port") from exc
    if port not in (None, 443):
        raise ValidationError("HTTP helper only permits default HTTPS port 443")
    host = (parsed.hostname or "").lower()
    if not host:
        raise ValidationError("HTTP helper requires a valid hostname")
    if allowed_hosts is not None and host not in allowed_hosts:
        raise ValidationError(f"Host {host!r} is not in allowed egress hosts")
    return url


def _read_bounded(resp: Any, max_bytes: int) -> bytes:
    cl = resp.headers.get("Content-Length") if hasattr(resp, "headers") and resp.headers else None
    cl_s = str(cl).strip() if cl is not None else ""
    if cl_s and cl_s.isascii() and cl_s.isdigit() and int(cl_s) > max_bytes:
        raise ProviderSchemaError(f"HTTP response Content-Length exceeds {max_bytes} bytes")
    if not hasattr(resp, "read"):
        raise ProviderSchemaError("Invalid HTTP response object")
    chunks: list[bytes] = []
    total = 0
    while True:
        try:
            chunk = resp.read(65536)
        except TypeError:
            # Support minimal test doubles whose read() takes no size argument
            chunk = resp.read()
            if len(chunk) > max_bytes:
                raise ProviderSchemaError(f"HTTP response exceeds {max_bytes} bytes") from None
            return chunk
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise ProviderSchemaError(f"HTTP response exceeds {max_bytes} bytes")
        chunks.append(chunk)
    return b"".join(chunks)


def _decompress_bounded_gzip(raw: bytes, max_bytes: int) -> bytes:
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
            data = gz.read(max_bytes + 1)
    except (gzip.BadGzipFile, zlib.error, EOFError, OSError) as exc:
        raise ProviderSchemaError(f"Corrupt gzip HTTP payload: {exc}") from exc
    if len(data) > max_bytes:
        raise ProviderSchemaError(f"Decompressed gzip response exceeds {max_bytes} bytes")
    return data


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


_SENSITIVE_REDIRECT_HEADERS = frozenset({"authorization", "cookie", "x-api-key", "x-openfigi-apikey"})


def _redact_text(text: str, secret: str) -> str:
    if not secret:
        return text
    for variant in (secret, urllib.parse.quote(secret, safe=""), urllib.parse.quote_plus(secret)):
        if variant:
            text = text.replace(variant, "[REDACTED]")
    return text


def _open_with_validated_redirects(
    url: str,
    *,
    headers: dict[str, str],
    data: bytes | None = None,
    method: str = "GET",
    timeout: float = 20.0,
    max_bytes: int = MAX_HTTP_RESPONSE_BYTES,
    allowed_hosts: frozenset[str] | None = ALLOWED_EGRESS_HOSTS,
) -> bytes:
    cur_url = _validate_https_url(url, allowed_hosts=allowed_hosts)
    cur_headers = dict(headers)
    for _hop in range(MAX_REDIRECT_HOPS + 1):
        req = urllib.request.Request(cur_url, data=data, headers=cur_headers, method=method)
        try:
            with _NO_REDIRECT_OPENER.open(req, timeout=timeout) as resp:
                raw = _read_bounded(resp, max_bytes)
                resp_headers = getattr(resp, "headers", None)
                ce = resp_headers.get("Content-Encoding", "") if resp_headers else ""
                if str(ce).strip().lower() == "gzip":
                    return _decompress_bounded_gzip(raw, max_bytes)
                return raw
        except urllib.error.HTTPError as exc:
            if exc.code in {301, 302, 303, 307, 308} and exc.headers and exc.headers.get("Location"):
                prev_host = (urllib.parse.urlparse(cur_url).hostname or "").lower()
                nxt = urllib.parse.urljoin(cur_url, exc.headers["Location"])
                exc.close()
                cur_url = _validate_https_url(nxt, allowed_hosts=allowed_hosts)
                next_host = (urllib.parse.urlparse(cur_url).hostname or "").lower()
                if next_host != prev_host:
                    cur_headers = {k: v for k, v in cur_headers.items() if k.lower() not in _SENSITIVE_REDIRECT_HEADERS}
                if exc.code in {301, 302, 303} and method == "POST":
                    method = "GET"
                    data = None
                    cur_headers = {k: v for k, v in cur_headers.items() if k.lower() != "content-type"}
                continue
            raise
    raise ProviderUnavailableError(f"Too many redirects on {url.split('?')[0]}")


def http_get_bytes(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    retries: int = 2,
    timeout: float = 20.0,
    redact_secret: str = "",
    max_bytes: int = MAX_HTTP_RESPONSE_BYTES,
    allowed_hosts: frozenset[str] | None = ALLOWED_EGRESS_HOSTS,
) -> bytes:
    """Fetch HTTPS bytes using pure stdlib urllib with allowlist, redirect guard, byte cap, and secret redaction."""
    _validate_https_url(url, allowed_hosts=allowed_hosts)
    req_headers = {"User-Agent": USER_AGENT, "Accept-Encoding": "gzip"}
    if headers:
        req_headers.update(headers)
    budget = _HTTP_BUDGET.get()
    if budget is not None:
        timeout, retries = min(timeout, budget[0]), min(retries, budget[1])
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            return _open_with_validated_redirects(
                url,
                headers=req_headers,
                method="GET",
                timeout=timeout,
                max_bytes=max_bytes,
                allowed_hosts=allowed_hosts,
            )
        except (ValidationError, ProviderSchemaError, ProviderUnavailableError):
            raise
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                raise ProviderRateLimitError(
                    f"HTTP 429 rate limited on {_redact_text(url.split('?')[0], redact_secret)}"
                ) from None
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
    msg = _redact_text(str(last_exc), redact_secret)
    safe_url = _redact_text(url.split("?")[0], redact_secret)
    raise ProviderUnavailableError(
        f"GET {safe_url} failed ({type(last_exc).__name__}): {msg}",
        status_code=last_exc.code if isinstance(last_exc, urllib.error.HTTPError) else None,
    ) from None


def http_post_json_bytes(
    url: str,
    payload: Any,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 20.0,
    max_bytes: int = MAX_HTTP_RESPONSE_BYTES,
    allowed_hosts: frozenset[str] | None = ALLOWED_EGRESS_HOSTS,
) -> bytes:
    """POST JSON over HTTPS with host allowlist, redirect guard, and streaming byte cap."""
    _validate_https_url(url, allowed_hosts=allowed_hosts)
    req_headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
    }
    if headers:
        req_headers.update(headers)
    budget = _HTTP_BUDGET.get()
    if budget is not None:
        timeout = min(timeout, budget[0])
    body = json.dumps(payload).encode("utf-8")
    try:
        return _open_with_validated_redirects(
            url,
            headers=req_headers,
            data=body,
            method="POST",
            timeout=timeout,
            max_bytes=max_bytes,
            allowed_hosts=allowed_hosts,
        )
    except (ValidationError, ProviderSchemaError):
        raise
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            raise ProviderRateLimitError(f"HTTP 429 rate limited on {url.split('?')[0]}") from None
        raise ProviderUnavailableError(
            f"POST {url.split('?')[0]} failed (HTTPError): {exc}", status_code=exc.code
        ) from None
    except Exception as exc:
        raise ProviderUnavailableError(f"POST {url.split('?')[0]} failed ({type(exc).__name__}): {exc}") from None
