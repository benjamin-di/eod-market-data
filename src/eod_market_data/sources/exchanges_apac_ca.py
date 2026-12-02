"""Official exchange sources for Canada (TMX/TSX), Singapore (SGX), and Australia (ASX) — stdlib only."""

from __future__ import annotations

import json
import math
import urllib.request
from datetime import UTC, date, datetime, timedelta

from ..calendars import SessionCalendar, WeekdaySessionCalendar
from ..models import Bar, Batch, ProviderSchemaError, ProviderUnavailableError, ValidationError
from .base import FetchTask, http_get_bytes, sha256_bytes

TMX_GRAPHQL_URL = "https://app-money.tmx.com/graphql"
SGX_STOCK_URL = "https://api.sgx.com/securities/v1.1/stocks/code/{code}"
ASX_STATS_URL = "https://asx.api.markitdigital.com/asx-research/1.0/companies/{code}/key-statistics"


def _post_json_bytes(url: str, payload: dict, *, headers: dict[str, str], timeout: float = 20.0) -> bytes:
    if not url.startswith("https://"):
        raise ValidationError("HTTP helper requires an https:// URL")
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except Exception as exc:
        raise ProviderUnavailableError(f"POST {url} failed ({type(exc).__name__}): {exc}") from None


def parse_tmx_timeseries(
    payload: dict,
    instrument_id: str,
    *,
    start: date,
    end: date,
    calendar: SessionCalendar | None = None,
    now: datetime | None = None,
    payload_sha256: str = "",
) -> Batch:
    """Aggregate TMX GraphQL `getTimeSeriesData` intraday buckets into completed daily EOD OHLCV bars."""
    rows = (payload.get("data") or {}).get("getTimeSeriesData") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise ProviderSchemaError("TMX GraphQL response missing data.getTimeSeriesData")
    cal = calendar or WeekdaySessionCalendar()
    now_utc = now or datetime.now(UTC)

    by_day: dict[date, list[tuple[str, float, float, float, float, float]]] = {}
    for rec in rows:
        if not isinstance(rec, dict) or not rec.get("dateTime"):
            continue
        dt_str = str(rec["dateTime"])
        try:
            d = date.fromisoformat(dt_str[:10])
            o = float(rec["open"])
            h = float(rec["high"])
            lo = float(rec["low"])
            c = float(rec["close"])
            vol = float(rec.get("volume") or 0.0)
        except (KeyError, TypeError, ValueError):
            continue
        if not (start <= d <= end) or not all(math.isfinite(x) for x in (o, h, lo, c, vol)) or c <= 0:
            continue
        if not cal.is_session("XTSE", d) or now_utc < cal.session_close_utc("XTSE", d) + timedelta(minutes=15):
            continue
        by_day.setdefault(d, []).append((dt_str, o, h, lo, c, vol))

    bars: list[Bar] = []
    for d in sorted(by_day):
        pts = sorted(by_day[d], key=lambda item: item[0])
        o = pts[0][1]
        h = max(p[2] for p in pts)
        lo = min(p[3] for p in pts)
        c = pts[-1][4]
        vol = sum(p[5] for p in pts)
        bars.append(
            Bar(
                instrument_id=instrument_id,
                trade_date=d,
                provider="tmx",
                open=o,
                high=max(h, o, c),
                low=min(lo, o, c),
                close=c,
                volume=vol,
                basis="unadjusted",
            )
        )
    if not bars:
        raise ProviderSchemaError(f"TMX returned no completed sessions for {instrument_id} in {start}..{end}")
    return Batch(source="tmx", bars=tuple(bars), payload_sha256=payload_sha256)


class TmxSource:
    """Official TMX / Toronto Stock Exchange (`XTSE`) GraphQL historical PullSource."""

    name = "tmx"
    basis = "unadjusted"
    granularity = "symbol_range"

    def __init__(self, *, calendar: SessionCalendar | None = None, post_json=_post_json_bytes) -> None:
        self.calendar = calendar or WeekdaySessionCalendar()
        self._post_json = post_json

    def fetch(self, task: FetchTask) -> Batch:
        bars: list[Bar] = []
        last_hash = ""
        start_ts = int(
            datetime(task.start_date.year, task.start_date.month, task.start_date.day, tzinfo=UTC).timestamp()
        )
        end_ts = int(
            (
                datetime(task.end_date.year, task.end_date.month, task.end_date.day, tzinfo=UTC) + timedelta(days=2)
            ).timestamp()
        )
        headers = {
            "User-Agent": "Mozilla/5.0",
            "Content-Type": "application/json",
            "Origin": "https://money.tmx.com",
            "Referer": "https://money.tmx.com/",
        }
        query = (
            "query($symbol: String!, $start: Int!, $end: Int!) {"
            " getTimeSeriesData(symbol: $symbol, interval: 1440, startDateTime: $start, endDateTime: $end) {"
            "  dateTime open high low close volume"
            " }"
            "}"
        )
        for tgt in task.targets:
            sym = tgt.symbol.strip().upper()
            if not sym:
                raise ValidationError("Empty TMX symbol")
            raw = self._post_json(
                TMX_GRAPHQL_URL,
                {"query": query, "variables": {"symbol": sym, "start": start_ts, "end": end_ts}},
                headers=headers,
                timeout=20.0,
            )
            last_hash = sha256_bytes(raw)
            batch = parse_tmx_timeseries(
                json.loads(raw.decode("utf-8")),
                tgt.instrument_id,
                start=task.start_date,
                end=task.end_date,
                calendar=self.calendar,
                payload_sha256=last_hash,
            )
            bars.extend(batch.bars)
        return Batch(source=self.name, bars=tuple(bars), payload_sha256=last_hash)


def parse_sgx_stock(
    payload: dict,
    instrument_id: str,
    *,
    code: str,
    session: date,
    payload_sha256: str = "",
) -> Batch:
    """Parse official SGX stock JSON (`ptd` + `pv` completed prior-session close)."""
    prices = (payload.get("data") or {}).get("prices") if isinstance(payload, dict) else None
    if not isinstance(prices, list) or not prices or not isinstance(prices[0], dict):
        raise ProviderSchemaError(f"SGX response missing data.prices for {code!r}")
    row = prices[0]
    if str(row.get("nc") or "").strip().upper() != code.strip().upper():
        raise ProviderSchemaError(f"SGX stock code mismatch: expected {code!r}, got {row.get('nc')!r}")
    ptd_raw = str(row.get("ptd") or "").strip()
    if len(ptd_raw) != 8 or not ptd_raw.isdigit():
        raise ProviderSchemaError(f"SGX missing valid ptd date: {ptd_raw!r}")
    ptd = date(int(ptd_raw[:4]), int(ptd_raw[4:6]), int(ptd_raw[6:8]))
    if ptd != session:
        raise ProviderSchemaError(f"SGX completed session {ptd} != requested {session}")
    pv = row.get("pv")
    if pv is None or isinstance(pv, bool):
        raise ProviderSchemaError(f"SGX missing completed close (pv) for {code!r}")
    close = float(pv)
    if not math.isfinite(close) or close <= 0:
        raise ProviderSchemaError(f"Invalid SGX close for {code!r}: {pv!r}")
    bar = Bar(
        instrument_id=instrument_id,
        trade_date=session,
        provider="sgx",
        close=close,
        volume=None,
        basis="unadjusted",
    )
    return Batch(source="sgx", bars=(bar,), payload_sha256=payload_sha256)


class SgxSource:
    """Official Singapore Exchange (`XSES`) completed-session stock/REIT/ETF PullSource."""

    name = "sgx"
    basis = "unadjusted"
    granularity = "symbol_range"

    def __init__(self, *, get_bytes=http_get_bytes) -> None:
        self._get_bytes = get_bytes

    def fetch(self, task: FetchTask) -> Batch:
        bars: list[Bar] = []
        last_hash = ""
        for tgt in task.targets:
            code = tgt.symbol.strip().upper()
            if not code or not code.isalnum():
                raise ValidationError(f"Invalid SGX stock code: {code!r}")
            raw = self._get_bytes(
                SGX_STOCK_URL.format(code=code),
                headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
                timeout=20.0,
            )
            last_hash = sha256_bytes(raw)
            batch = parse_sgx_stock(
                json.loads(raw.decode("utf-8")),
                tgt.instrument_id,
                code=code,
                session=task.end_date,
                payload_sha256=last_hash,
            )
            bars.extend(batch.bars)
        return Batch(source=self.name, bars=tuple(bars), payload_sha256=last_hash)


def parse_asx_key_statistics(
    payload: dict,
    instrument_id: str,
    *,
    session: date,
    expected_isin: str | None = None,
    payload_sha256: str = "",
) -> Batch:
    """Parse official ASX `key-statistics` JSON (`priceClose` = completed prior session close)."""
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        raise ProviderSchemaError("ASX key-statistics payload missing data object")
    if expected_isin:
        got_isin = str(data.get("isin") or "").strip().upper()
        if got_isin != expected_isin.strip().upper():
            raise ProviderSchemaError(f"ASX ISIN mismatch: expected {expected_isin!r}, got {got_isin!r}")
    raw_close = data.get("priceClose")
    if raw_close is None or isinstance(raw_close, bool):
        raise ProviderSchemaError("ASX key-statistics missing priceClose")
    close = float(raw_close)
    if not math.isfinite(close) or close <= 0:
        raise ProviderSchemaError(f"Invalid ASX close: {raw_close!r}")
    bar = Bar(
        instrument_id=instrument_id,
        trade_date=session,
        provider="asx",
        close=close,
        volume=None,
        basis="unadjusted",
    )
    return Batch(source="asx", bars=(bar,), payload_sha256=payload_sha256)


class AsxSource:
    """Official Australian Securities Exchange (`XASX`) completed-session equity/ETF PullSource."""

    name = "asx"
    basis = "unadjusted"
    granularity = "symbol_range"

    def __init__(self, *, get_bytes=http_get_bytes) -> None:
        self._get_bytes = get_bytes

    def fetch(self, task: FetchTask) -> Batch:
        bars: list[Bar] = []
        last_hash = ""
        for tgt in task.targets:
            code = tgt.symbol.strip().upper()
            if not code or not code.isalnum():
                raise ValidationError(f"Invalid ASX code: {code!r}")
            raw = self._get_bytes(
                ASX_STATS_URL.format(code=code),
                headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
                timeout=20.0,
            )
            last_hash = sha256_bytes(raw)
            batch = parse_asx_key_statistics(
                json.loads(raw.decode("utf-8")),
                tgt.instrument_id,
                session=task.end_date,
                expected_isin=tgt.config.get("isin"),
                payload_sha256=last_hash,
            )
            bars.extend(batch.bars)
        return Batch(source=self.name, bars=tuple(bars), payload_sha256=last_hash)
