"""Twelve Data EOD equities, FX, and 17:00 America/New_York spot gold fetchers."""

from __future__ import annotations

import json
import math
import os
import sys
import time as _time
from collections import deque
from datetime import date, datetime, time, timedelta
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

import pandas as pd

TWELVEDATA_BASE = "https://api.twelvedata.com/time_series"
TD_MAX_PER_MINUTE = 8
TD_THROTTLE_MARGIN_S = 5.0
_td_calls: deque[float] = deque()
_td_warned = False

GOLD_SPOT_SERIES = "CMD:XAUUSD.CLOSE"
GOLD_SPOT_SOURCE = "Twelve Data XAU/USD spot; 17:00 America/New_York; USD/troy oz"
NY = ZoneInfo("America/New_York")
CHUNK_DAYS = 35
CHUNK_PAUSE_S = 9.0


def _td_throttle() -> None:
    now = _time.monotonic()
    while _td_calls and now - _td_calls[0] >= 60:
        _td_calls.popleft()
    if len(_td_calls) >= TD_MAX_PER_MINUTE:
        _time.sleep(60 - (now - _td_calls[0]) + TD_THROTTLE_MARGIN_S)
    _td_calls.append(_time.monotonic())


def td_symbol(sec) -> str | None:
    """Return the Twelve Data symbol for plain US USD equities/ETFs, else None."""
    if sec.yf_ticker and sec.currency == "USD" and "." not in sec.yf_ticker:
        return sec.yf_ticker
    return None


def fetch_twelvedata(symbol: str, start: date, end: date) -> pd.DataFrame:
    """Daily closes from Twelve Data; returns empty DataFrame on missing key/error."""
    global _td_warned
    if start > end:
        return pd.DataFrame(columns=["Close", "Volume"])
    key = os.environ.get("TWELVEDATA_API_KEY")
    if not key:
        if not _td_warned:
            print("    ! TWELVEDATA_API_KEY unset; Twelve Data gap-fill disabled", file=sys.stderr)
            _td_warned = True
        return pd.DataFrame(columns=["Close", "Volume"])
    params = {
        "symbol": symbol,
        "interval": "1day",
        "start_date": start.isoformat(),
        "end_date": (end + timedelta(days=1)).isoformat(),
        "country": "United States",
        "order": "ASC",
        "outputsize": "100",
        "apikey": key,
        "format": "JSON",
    }
    url = TWELVEDATA_BASE + "?" + urlencode(params)
    try:
        _td_throttle()
        req = Request(url, headers={"User-Agent": "eod-market-data/0.1"})
        with urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception as exc:
        print(f"    ! Twelve Data fetch error for {symbol} ({type(exc).__name__})", file=sys.stderr)
        return pd.DataFrame(columns=["Close", "Volume"])
    if not isinstance(data, dict) or data.get("status") == "error" or "values" not in data:
        msg = str(data.get("message") if isinstance(data, dict) else "unexpected payload").replace(key, "[REDACTED]")
        print(f"    ! Twelve Data no data for {symbol}: {msg}", file=sys.stderr)
        return pd.DataFrame(columns=["Close", "Volume"])
    rows: dict[date, tuple[float, float]] = {}
    for bar in data.get("values") or []:
        try:
            d = pd.to_datetime(bar["datetime"]).date()
            close = float(bar["close"])
        except (ValueError, TypeError, KeyError):
            continue
        if not start <= d <= end or not math.isfinite(close) or close <= 0:
            continue
        try:
            vol = float(bar.get("volume") or 0.0)
        except (ValueError, TypeError):
            vol = 0.0
        rows[d] = (close, vol)
    if not rows:
        return pd.DataFrame(columns=["Close", "Volume"])
    items = sorted(rows.items())
    return pd.DataFrame(
        {"Close": [c for _, (c, _) in items], "Volume": [v for _, (_, v) in items]},
        index=[d for d, _ in items],
    )


def fetch_twelvedata_fx(pair: str, start: date, end: date) -> pd.Series:
    """Daily EOD FX close from Twelve Data for a Yahoo-style pair like 'EURUSD=X' -> 'EUR/USD'."""
    global _td_warned
    if not pair or start > end:
        return pd.Series(dtype=float)
    key = os.environ.get("TWELVEDATA_API_KEY")
    if not key:
        if not _td_warned:
            print("    ! TWELVEDATA_API_KEY unset; FX falls back to yfinance", file=sys.stderr)
            _td_warned = True
        return pd.Series(dtype=float)
    clean = pair.replace("=X", "")
    td_sym = f"{clean[:3]}/{clean[3:6]}" if "/" not in clean else clean
    params = {
        "symbol": td_sym,
        "interval": "1day",
        "start_date": start.isoformat(),
        "end_date": (end + timedelta(days=1)).isoformat(),
        "order": "ASC",
        "outputsize": "5000",
        "apikey": key,
        "format": "JSON",
    }
    url = TWELVEDATA_BASE + "?" + urlencode(params)
    try:
        _td_throttle()
        req = Request(url, headers={"User-Agent": "eod-market-data/0.1"})
        with urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception as exc:
        print(f"    ! Twelve Data FX error for {td_sym} ({type(exc).__name__})", file=sys.stderr)
        return pd.Series(dtype=float)
    if not isinstance(data, dict) or data.get("status") == "error" or "values" not in data:
        msg = str(data.get("message") if isinstance(data, dict) else "unexpected payload").replace(key, "[REDACTED]")
        print(f"    ! Twelve Data FX no data for {td_sym}: {msg}", file=sys.stderr)
        return pd.Series(dtype=float)
    rows: dict[date, float] = {}
    for bar in data.get("values") or []:
        try:
            day = pd.to_datetime(bar["datetime"]).date()
            close = float(bar["close"])
            if start <= day <= end and math.isfinite(close) and close > 0:
                rows[day] = close
        except (ValueError, TypeError, KeyError):
            continue
    return pd.Series(rows).sort_index() if rows else pd.Series(dtype=float)


def fetch_gold_payload(start: date, end: date) -> dict:
    """Fetch 1h America/New_York XAU/USD spot bars from Twelve Data without exposing the API key."""
    key = os.environ.get("TWELVEDATA_API_KEY")
    if not key:
        raise ValueError("TWELVEDATA_API_KEY unset; spot gold unavailable")
    params = dict(
        symbol="XAU/USD",
        interval="1h",
        timezone="America/New_York",
        start_date=str(start),
        end_date=str(end + timedelta(days=1)),
        outputsize=1000,
        order="ASC",
        apikey=key,
    )
    request = Request(TWELVEDATA_BASE + "?" + urlencode(params), headers={"User-Agent": "eod-market-data/0.1"})
    try:
        with urlopen(request, timeout=30) as response:
            payload = json.load(response)
    except Exception as error:
        raise ValueError(f"Twelve Data spot request failed ({type(error).__name__})") from None
    if not isinstance(payload, dict) or payload.get("status") != "ok":
        code = payload.get("code") if isinstance(payload, dict) else None
        code = code if isinstance(code, int) else "unknown"
        raise ValueError(f"Twelve Data spot response unavailable (code {code})")
    return payload


def daily_gold_closes(payload: dict, start: date, asof: date, now: datetime) -> dict[date, float]:
    """Extract validated 16:00-17:00 America/New_York weekday closes from Twelve Data payload."""
    meta = payload.get("meta", {})
    expected = dict(
        symbol="XAU/USD",
        interval="1h",
        currency_base="Gold Spot",
        currency_quote="US Dollar",
        type="Precious Metal",
    )
    if any(meta.get(k) != v for k, v in expected.items()):
        raise ValueError("Spot gold instrument, units or interval mismatch")
    if now.tzinfo is None:
        raise ValueError("Spot gold completion check requires an aware time")
    values: dict[date, float] = {}
    for bar in payload.get("values", []):
        observed = datetime.strptime(bar["datetime"], "%Y-%m-%d %H:%M:%S")
        if observed.time() != time(16):
            continue
        d = observed.date()
        if not start <= d <= asof or d.weekday() >= 5:
            continue
        if now < datetime.combine(d, time(17, 5), NY):
            continue
        value = float(bar["close"])
        if not math.isfinite(value) or value <= 0:
            raise ValueError("Invalid spot gold close")
        if d in values and values[d] != value:
            raise ValueError("Conflicting spot gold closes for one date")
        values[d] = value
    return values


def _gold_rows(values: dict[date, float]) -> list[dict]:
    return [
        dict(
            Date=d,
            ISIN=GOLD_SPOT_SERIES,
            Ticker="XAU/USD",
            Bloomberg="XAUUSD.CLOSE",
            Name="Gold spot",
            **{
                "Asset class": "Commodity",
                "Currency": "USD",
                "Close local": value,
                "FX EUR/Local": None,
                "Close EUR": None,
                "Volume": 0.0,
                "Source": GOLD_SPOT_SOURCE,
            },
        )
        for d, value in sorted(values.items())
    ]


def gold_spot_rows(asof: date, now: datetime) -> list[dict]:
    start = asof - timedelta(days=14)
    return _gold_rows(daily_gold_closes(fetch_gold_payload(start, asof), start, asof, now))


def gold_spot_backfill_rows(start: date, end: date, now: datetime) -> list[dict]:
    values: dict[date, float] = {}
    chunk_start = start
    while chunk_start <= end:
        if values and CHUNK_PAUSE_S:
            _time.sleep(CHUNK_PAUSE_S)
        chunk_end = min(end, chunk_start + timedelta(days=CHUNK_DAYS - 1))
        values.update(daily_gold_closes(fetch_gold_payload(chunk_start, chunk_end), chunk_start, chunk_end, now))
        chunk_start = chunk_end + timedelta(days=1)
    return _gold_rows(values)
