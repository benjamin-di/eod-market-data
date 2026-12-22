"""Official Nasdaq historical JSON source covering both Nasdaq (XNAS) and NYSE (XNYS) US equities."""

from __future__ import annotations

import json
import math
import re
from datetime import UTC, date, datetime, timedelta
from urllib.parse import urlencode

from ..calendars import SessionCalendar, WeekdaySessionCalendar
from ..models import Bar, Batch, ProviderNoDataError, ProviderSchemaError, ValidationError
from .base import FetchTask, http_get_bytes, sha256_bytes

_SAFE_SYMBOL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,15}$")


def _usd_price(raw: object) -> float:
    if not isinstance(raw, str) or not raw.startswith("$"):
        raise ProviderSchemaError(f"Nasdaq USD price missing '$': {raw!r}")
    s = raw[1:].replace(",", "").strip()
    try:
        val = float(s)
    except ValueError as exc:
        raise ProviderSchemaError(f"Invalid Nasdaq price: {raw!r}") from exc
    if not math.isfinite(val) or val <= 0:
        raise ProviderSchemaError(f"Invalid Nasdaq price: {raw!r}")
    return val


def _opt_usd_price(raw: object) -> float | None:
    if raw is None or raw in ("", "N/A"):
        return None
    return _usd_price(raw)


def _vol_num(raw: object) -> float | None:
    if raw is None or raw in ("", "N/A"):
        return None
    if not isinstance(raw, str):
        raise ProviderSchemaError(f"Invalid Nasdaq volume: {raw!r}")
    try:
        val = float(raw.replace(",", "").strip())
    except ValueError as exc:
        raise ProviderSchemaError(f"Invalid Nasdaq volume: {raw!r}") from exc
    if not math.isfinite(val) or val < 0 or val != int(val):
        raise ProviderSchemaError(f"Invalid Nasdaq volume: {raw!r}")
    return val


def parse_nasdaq_historical(
    payload: dict,
    instrument_id: str,
    *,
    symbol: str,
    mic: str = "XNAS",
    start: date,
    end: date,
    calendar: SessionCalendar | None = None,
    now: datetime | None = None,
    payload_sha256: str = "",
) -> Batch:
    """Parse Nasdaq historical JSON (supports both XNAS and XNYS listings, basis='split_adjusted')."""
    if not isinstance(payload, dict) or not isinstance(payload.get("status"), dict):
        raise ProviderSchemaError("Nasdaq payload malformed")
    if payload["status"].get("rCode") != 200:
        raise ProviderSchemaError(f"Nasdaq application error: {payload['status'].get('rCode')}")
    data = payload.get("data") or {}
    table = data.get("tradesTable") or {}
    headers = table.get("headers") or {}
    if (
        not isinstance(headers, dict)
        or data.get("symbol") != symbol
        or any(headers.get(k) != v for k, v in {"date": "Date", "close": "Close/Last", "volume": "Volume"}.items())
    ):
        raise ProviderSchemaError("Nasdaq symbol or table schema mismatch")

    records = table.get("rows") or []
    if not isinstance(records, list):
        raise ProviderSchemaError("Nasdaq rows are not a list")

    cal = calendar or WeekdaySessionCalendar()
    now_utc = now or datetime.now(UTC)
    bars: list[Bar] = []
    for rec in records:
        if not isinstance(rec, dict):
            raise ProviderSchemaError("Nasdaq row is not an object")
        try:
            d = datetime.strptime(rec["date"], "%m/%d/%Y").date()
        except (KeyError, TypeError, ValueError) as exc:
            raise ProviderSchemaError(f"Invalid Nasdaq date: {rec.get('date')!r}") from exc
        if not (start <= d <= end):
            continue
        if not cal.is_session(mic, d) or now_utc < cal.session_close_utc(mic, d) + timedelta(minutes=15):
            continue
        close = _usd_price(rec.get("close"))
        open_val = _opt_usd_price(rec.get("open"))
        high = _opt_usd_price(rec.get("high"))
        low = _opt_usd_price(rec.get("low"))
        vol = _vol_num(rec.get("volume"))
        bars.append(
            Bar(
                instrument_id=instrument_id,
                trade_date=d,
                provider="nasdaq",
                open=open_val,
                high=high,
                low=low,
                close=close,
                volume=vol,
                basis="split_adjusted",
            )
        )
    if not bars:
        raise ProviderNoDataError(f"Nasdaq returned no completed sessions for {symbol} in {start}..{end}")
    bars.sort(key=lambda b: b.trade_date)
    return Batch(source="nasdaq", bars=tuple(bars), payload_sha256=payload_sha256)


class NasdaqSource:
    """Official Nasdaq historical JSON PullSource (covers both XNAS and XNYS equities)."""

    name = "nasdaq"
    basis = "split_adjusted"
    granularity = "symbol_range"

    def __init__(self, *, calendar: SessionCalendar | None = None, get_bytes=http_get_bytes) -> None:
        self.calendar = calendar or WeekdaySessionCalendar()
        self._get_bytes = get_bytes

    def fetch(self, task: FetchTask) -> Batch:
        bars: list[Bar] = []
        last_hash = ""
        for tgt in task.targets:
            sym = tgt.symbol.strip().upper()
            if not _SAFE_SYMBOL_RE.fullmatch(sym):
                raise ValidationError(f"Invalid Nasdaq symbol: {sym!r}")
            query = urlencode(
                {
                    "assetclass": "stocks",
                    "fromdate": (task.start_date - timedelta(days=1)).isoformat(),
                    "todate": task.end_date.isoformat(),
                    "limit": max((task.end_date - task.start_date).days + 10, 20),
                }
            )
            url = f"https://api.nasdaq.com/api/quote/{sym}/historical?{query}"
            raw = self._get_bytes(
                url,
                headers={
                    "User-Agent": "Mozilla/5.0",
                    "Accept": "application/json",
                    "Referer": "https://www.nasdaq.com/",
                    "Origin": "https://www.nasdaq.com",
                },
                timeout=20.0,
            )
            last_hash = sha256_bytes(raw)
            batch = parse_nasdaq_historical(
                json.loads(raw.decode("utf-8")),
                tgt.instrument_id,
                symbol=sym,
                mic=tgt.mic or "XNAS",
                start=task.start_date,
                end=task.end_date,
                calendar=self.calendar,
                payload_sha256=last_hash,
            )
            bars.extend(batch.bars)
        return Batch(source=self.name, bars=tuple(bars), payload_sha256=last_hash)
