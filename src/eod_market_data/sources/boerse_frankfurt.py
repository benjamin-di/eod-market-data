"""Official Börse Frankfurt / Xetra (XFRA, XETR) public MDS history & REST bond reference source."""

from __future__ import annotations

import hashlib
import json
import math
import re
import threading
import time
import urllib.parse
from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any

from ..calendars import SessionCalendar, WeekdaySessionCalendar
from ..models import (
    Bar,
    Batch,
    Point,
    ProviderSchemaError,
    ProviderUnavailableError,
    ValidationError,
)
from .base import _HTTP_BUDGET, FetchTask, RowAudit, http_get_bytes, sha256_bytes

BF_API_BASE = "https://api.live.deutsche-boerse.com/v1/data"
BF_HOME = "https://live.deutsche-boerse.com/"
BF_TOKEN_URL = "https://api.live.deutsche-boerse.com/v1/mdstokenservice/token"  # noqa: S105
BF_WS_URL = "wss://api.live.deutsche-boerse.com/v1/mds/ws"

BF_MICS: dict[str, str] = {"XFRA": "FRA", "XETR": "ETR"}
_BUNDLE_RE = re.compile(r'(?<=src=")main\.\w*\.js')
_SALT_RE = re.compile(r'tracing:\{salt:"([^"]+)"')
_MDS_TRACING_RE = re.compile(r'mds:\{[^}]*tracingId:"([^"]+)"')


def _parse_iso_date(raw: Any) -> date | None:
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if len(s) < 10:
        return None
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        return None


def _finite_float(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return val if math.isfinite(val) else None


def parse_boerse_frankfurt_snapshot(
    rows_in: list[dict[str, Any]],
    instrument_id: str,
    *,
    start: date,
    end: date,
    price_unit: str = "currency",
    provider: str = "boerse_frankfurt",
    payload_sha256: str = "",
) -> Batch:
    """Parse Börse Frankfurt MDS `dataTimeseries` rows into a `Batch` of `Bar` or `Point` records."""
    if price_unit not in {"currency", "pct_of_par"}:
        raise ValidationError(f"Unsupported Börse Frankfurt price_unit: {price_unit!r}")

    audit = RowAudit()
    dedup: dict[date, tuple[float, dict[str, Any]]] = {}
    for row in rows_in:
        if not isinstance(row, dict):
            audit.rejected += 1
            continue
        d = _parse_iso_date(row.get("date"))
        if d is None:
            audit.rejected += 1
            continue
        if not (start <= d <= end):
            audit.understood += 1
            continue
        close = audit.number(row.get("close"), positive=True)
        if close is None:
            continue
        dedup[d] = (close, row)

    bars: list[Bar] = []
    points: list[Point] = []
    for d, (close, row) in sorted(dedup.items()):
        if price_unit == "pct_of_par":
            points.append(
                Point(
                    series_id=instrument_id,
                    field="clean_price_pct",
                    trade_date=d,
                    value=close,
                    provider=provider,
                )
            )
            continue
        open_v = _finite_float(row.get("open"))
        high_v = _finite_float(row.get("high"))
        low_v = _finite_float(row.get("low"))
        vol_v = _finite_float(row.get("turnoverPieces"))
        if vol_v is None:
            vol_v = _finite_float(row.get("quantity"))
        open_p = open_v if (open_v is not None and open_v > 0) else None
        high_p = high_v if (high_v is not None and high_v > 0) else None
        low_p = low_v if (low_v is not None and low_v > 0) else None
        if high_p is not None:
            high_p = max(high_p, close) if open_p is None else max(high_p, open_p, close)
        if low_p is not None:
            low_p = min(low_p, close) if open_p is None else min(low_p, open_p, close)
        if high_p is not None and low_p is not None and low_p > high_p:
            low_p, high_p = high_p, low_p
        volume = vol_v if (vol_v is not None and vol_v >= 0) else None
        bars.append(
            Bar(
                instrument_id=instrument_id,
                trade_date=d,
                provider=provider,
                basis="unadjusted",
                open=open_p,
                high=high_p,
                low=low_p,
                close=close,
                volume=volume,
                is_final=True,
            )
        )

    if not bars and not points:
        raise audit.empty_error(
            f"Börse Frankfurt returned no observations for {instrument_id} in {start}..{end}",
            nothing_sent=len(rows_in) == 0,
        )

    return Batch(
        source=provider,
        bars=tuple(bars),
        points=tuple(points),
        payload_sha256=payload_sha256,
    )


class BoerseFrankfurtSource:
    """Official Börse Frankfurt / Xetra (XFRA, XETR) EOD history (MDS WebSocket) & bond master-data (REST)."""

    name = "boerse_frankfurt"
    basis = "unadjusted"
    granularity = "symbol_range"

    def __init__(
        self,
        *,
        calendar: SessionCalendar | None = None,
        get_bytes: Callable[..., bytes] | None = None,
        ws_connect: Callable[..., Any] | None = None,
        timeout: float = 30.0,
        ws_deadline_seconds: float = 45.0,
    ) -> None:
        self.calendar = calendar or WeekdaySessionCalendar()
        self._get_bytes = get_bytes or http_get_bytes
        self._ws_connect = ws_connect
        self.timeout = timeout
        self.ws_deadline_seconds = ws_deadline_seconds
        self._lock = threading.Lock()
        self._salt: str | None = None
        self._mds_tracing_id: str | None = None

    def clear_cache(self) -> None:
        """Reset cached SPA tracing salt and MDS tracing ID."""
        with self._lock:
            self._salt = None
            self._mds_tracing_id = None

    def _resolve_tracing(self) -> tuple[str, str | None]:
        with self._lock:
            if self._salt is not None:
                return self._salt, self._mds_tracing_id

        try:
            home_html = self._get_bytes(
                BF_HOME,
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=self.timeout,
            ).decode("utf-8", "replace")
        except Exception as exc:
            raise ProviderUnavailableError(f"Frankfurt SPA fetch failed: {exc}") from exc

        bundles = _BUNDLE_RE.findall(home_html)
        if not bundles:
            raise ProviderSchemaError("Frankfurt main JS bundle not found in homepage")
        bundle_url = urllib.parse.urljoin(BF_HOME, bundles[0])
        try:
            js = self._get_bytes(
                bundle_url,
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=self.timeout,
            ).decode("utf-8", "replace")
        except Exception as exc:
            raise ProviderUnavailableError(f"Frankfurt JS bundle fetch failed: {exc}") from exc

        salts = _SALT_RE.findall(js)
        if not salts:
            raise ProviderSchemaError("Frankfurt tracing salt not found in JS bundle")
        mds_match = _MDS_TRACING_RE.search(js)
        salt = salts[0]
        mds_tracing_id = mds_match.group(1) if mds_match else None
        with self._lock:
            self._salt = salt
            self._mds_tracing_id = mds_tracing_id
        return salt, mds_tracing_id

    def build_headers(self, url: str, *, now: datetime | None = None) -> dict[str, str]:
        """Build public SPA tracing headers (no personal credentials or login)."""
        salt, mds_tracing_id = self._resolve_tracing()
        utc = (now or datetime.now(UTC)).astimezone(UTC)
        timestr = utc.isoformat(timespec="seconds").replace("+00:00", "Z")
        headers: dict[str, str] = {
            "User-Agent": "Mozilla/5.0",
            "accept": "application/json, text/plain, */*",
            "client-date": timestr,
            "x-client-traceid": hashlib.md5((timestr + url + salt).encode("utf-8"), usedforsecurity=False).hexdigest(),
            "x-security": hashlib.md5(utc.strftime("%Y%m%d%H%M").encode("utf-8"), usedforsecurity=False).hexdigest(),
            "origin": BF_HOME.rstrip("/"),
            "referer": BF_HOME,
        }
        if url == BF_TOKEN_URL:
            if not mds_tracing_id:
                raise ProviderSchemaError("Frankfurt MDS tracing ID unavailable")
            stamp = utc.isoformat(timespec="milliseconds").replace("+00:00", "Z")
            trace = "/mdstokenservice/token@" + stamp + "W" + mds_tracing_id
            headers["X-Request-Datetime"] = stamp
            headers["X-Request-Trace-ID"] = hashlib.sha256(trace.encode("utf-8")).hexdigest()
        return headers

    def _get_ws_connect(self) -> Callable[..., Any]:
        if self._ws_connect is not None:
            return self._ws_connect
        try:
            from websockets.sync.client import connect
        except ImportError as exc:
            raise ProviderUnavailableError(
                "Börse Frankfurt MDS history requires the optional 'frankfurt' extra: "
                "pip install 'eod-market-data[frankfurt]'"
            ) from exc
        return connect

    def _fetch_history_snapshot(self, params: dict[str, Any]) -> dict[str, Any]:
        mic = str(params["mic"]).upper()
        if mic not in BF_MICS:
            raise ValueError(f"Unsupported Frankfurt history MIC: {mic}")
        isin = str(params["isin"]).strip().upper()
        min_date = str(params["minDate"])
        max_date = str(params["maxDate"])

        token_raw = self._get_bytes(
            BF_TOKEN_URL,
            headers=self.build_headers(BF_TOKEN_URL),
            timeout=self.timeout,
            retries=1,
        )
        try:
            token = json.loads(token_raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProviderSchemaError("Invalid Frankfurt guest token JSON") from exc
        if not isinstance(token, dict) or not isinstance(token.get("token"), str) or not token["token"]:
            raise ProviderUnavailableError("Frankfurt guest token unavailable")

        query = f"{isin}@{BF_MICS[mic]}"
        series: dict[str, Any] = {
            "resolution": "1D",
            "marketstateId": query,
            "start": f"{min_date}T00:00:00.000Z",
            "end": f"{max_date}T23:59:00.000Z",
            "cleanSplits": False,
            "cleanDividends": False,
            "cleanDistributions": False,
            "cleanSubscriptions": False,
        }
        if mic == "XETR":
            series["marketstateId"] = f"DELAYED[{query}]"
            series["quality"] = "DELAYED"

        budget = _HTTP_BUDGET.get()
        open_timeout = min(20.0, budget[0]) if budget is not None else 20.0
        close_timeout = min(5.0, budget[0]) if budget is not None else 5.0
        ws_deadline = min(self.ws_deadline_seconds, budget[0]) if budget is not None else self.ws_deadline_seconds

        connect = self._get_ws_connect()
        with connect(
            BF_WS_URL, origin=BF_HOME.rstrip("/"), open_timeout=open_timeout, close_timeout=close_timeout
        ) as ws:
            deadline = time.monotonic() + ws_deadline

            def _recv(request_id: str) -> dict[str, Any]:
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("Frankfurt snapshot did not complete")
                    raw_msg = ws.recv(timeout=remaining)
                    try:
                        message = json.loads(raw_msg)
                    except (TypeError, json.JSONDecodeError) as exc:
                        raise ProviderSchemaError("Invalid Frankfurt MDS message") from exc
                    if not isinstance(message, dict):
                        raise ProviderSchemaError("Invalid Frankfurt MDS message")
                    if message.get("isError"):
                        # Provider error payloads may echo session material; never forward them.
                        raise ProviderUnavailableError("Frankfurt MDS request rejected")
                    if message.get("requestId") == request_id:
                        return message

            ws.send(json.dumps({"requestId": "bf-auth", "subscribeAuthentication": token}))
            auth_msg = _recv("bf-auth")
            ttl = (auth_msg.get("dataAuthentication") or {}).get("secondsToLive", 0)
            if not isinstance(ttl, (int, float)) or ttl <= 30:
                raise ProviderUnavailableError("Frankfurt guest session unavailable")

            ws.send(json.dumps({"requestId": "bf-history", "listTimeseries": series}))
            rows: list[dict[str, Any]] = []
            while True:
                message = _recv("bf-history")
                if message.get("dataTimeseries"):
                    bar = message["dataTimeseries"]
                    if isinstance(bar, dict):
                        rows.append({**bar, "turnoverPieces": bar.get("quantity")})
                if message.get("isComplete"):
                    return {"data": rows, "totalCount": len(rows)}

    def fetch_data(self, endpoint: str, params: dict[str, Any]) -> dict[str, Any]:
        """Fetch Frankfurt `price_history` (public MDS) or `master_data_bond` (signed REST)."""
        if endpoint == "price_history":
            return self._fetch_history_snapshot(params)
        if endpoint != "master_data_bond":
            raise ValueError(f"Unsupported Frankfurt data endpoint: {endpoint}")
        url = f"{BF_API_BASE}/{endpoint}?{urllib.parse.urlencode(params)}"
        raw = self._get_bytes(url, headers=self.build_headers(url), timeout=self.timeout)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProviderSchemaError(f"Invalid Frankfurt {endpoint} JSON") from exc
        if not isinstance(payload, dict):
            raise ProviderSchemaError(f"Unexpected Frankfurt {endpoint} payload type")
        return payload

    def fetch(self, task: FetchTask) -> Batch:
        """Fetch EOD bars (equities/ETFs) or clean-price points (bonds) for each target in `task`."""
        all_bars: list[Bar] = []
        all_points: list[Point] = []
        last_sha = ""
        for target in task.targets:
            isin = str(target.config.get("isin") or target.symbol).strip().upper()
            mic = str(target.mic or target.config.get("mic") or "XFRA").strip().upper()
            if mic not in BF_MICS:
                raise ValidationError(f"Unsupported Börse Frankfurt MIC: {mic!r} (expected XFRA or XETR)")
            price_unit = str(target.config.get("price_unit") or "currency")
            if target.config.get("kind") == "bond":
                price_unit = "pct_of_par"
            payload = self.fetch_data(
                "price_history",
                {
                    "isin": isin,
                    "mic": mic,
                    "minDate": task.start_date.isoformat(),
                    "maxDate": task.end_date.isoformat(),
                },
            )
            rows_in = payload.get("data")
            if not isinstance(rows_in, list):
                raise ProviderSchemaError("Invalid Frankfurt history response")
            last_sha = sha256_bytes(json.dumps(rows_in, sort_keys=True).encode("utf-8"))
            batch = parse_boerse_frankfurt_snapshot(
                rows_in,
                target.instrument_id,
                start=task.start_date,
                end=task.end_date,
                price_unit=price_unit,
                provider=self.name,
                payload_sha256=last_sha,
            )
            all_bars.extend(batch.bars)
            all_points.extend(batch.points)
        return Batch(
            source=self.name,
            bars=tuple(all_bars),
            points=tuple(all_points),
            payload_sha256=last_sha,
        )


_DEFAULT_SOURCE = BoerseFrankfurtSource()


def fetch_bf_data(endpoint: str, params: dict[str, Any]) -> dict[str, Any]:
    """Convenience wrapper using a shared `BoerseFrankfurtSource` instance."""
    return _DEFAULT_SOURCE.fetch_data(endpoint, params)
