"""Alpha Vantage TIME_SERIES_DAILY backup gap-fill fetcher (throttled and budget-capped)."""

from __future__ import annotations

import json
import os
import sys
import time as _time
from datetime import date
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import pandas as pd

ALPHAVANTAGE_BASE = "https://www.alphavantage.co/query"
AV_MIN_INTERVAL_S = 13.0
AV_MAX_PER_RUN = 24
_av_warned = False
_av_quota = False
_av_calls = 0
_av_last_call: float | None = None


def _redact(text: object, secret: str) -> str:
    rendered = str(text)
    return rendered.replace(secret, "[REDACTED]") if secret else rendered


def reset_state() -> None:
    """Reset per-run throttle/quota counters (intended for tests and fresh runs)."""
    global _av_warned, _av_quota, _av_calls, _av_last_call
    _av_warned = False
    _av_quota = False
    _av_calls = 0
    _av_last_call = None


def av_symbol(sec) -> str | None:
    """Return explicit `av_symbol`, or bare ticker for US plain-ticker USD equities."""
    if getattr(sec, "av_symbol", None):
        return sec.av_symbol
    if sec.yf_ticker and sec.currency == "USD" and "." not in sec.yf_ticker:
        return sec.yf_ticker
    return None


def fetch_alphavantage(symbol: str, start: date, end: date) -> pd.DataFrame:
    """Daily closes from Alpha Vantage TIME_SERIES_DAILY (unadjusted, compact=last 100 bars)."""
    global _av_warned, _av_quota, _av_calls, _av_last_call
    if start > end or _av_quota or _av_calls >= AV_MAX_PER_RUN:
        return pd.DataFrame(columns=["Close", "Volume"])
    key = os.environ.get("ALPHAVANTAGE_API_KEY")
    if not key:
        if not _av_warned:
            print("    ! ALPHAVANTAGE_API_KEY unset; Alpha Vantage gap-fill disabled", file=sys.stderr)
            _av_warned = True
        return pd.DataFrame(columns=["Close", "Volume"])
    if _av_last_call is not None:
        elapsed = _time.monotonic() - _av_last_call
        if elapsed < AV_MIN_INTERVAL_S:
            _time.sleep(AV_MIN_INTERVAL_S - elapsed)
    params = {
        "function": "TIME_SERIES_DAILY",
        "symbol": symbol,
        "outputsize": "compact",
        "datatype": "json",
        "apikey": key,
    }
    url = ALPHAVANTAGE_BASE + "?" + urlencode(params)
    try:
        _av_last_call = _time.monotonic()
        _av_calls += 1
        req = Request(url, headers={"User-Agent": "eod-market-data/0.1"})
        with urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception as exc:
        print(f"    ! Alpha Vantage fetch error for {symbol} ({type(exc).__name__})", file=sys.stderr)
        return pd.DataFrame(columns=["Close", "Volume"])
    ts = data.get("Time Series (Daily)") if isinstance(data, dict) else None
    if not ts and isinstance(data, dict) and (data.get("Note") or data.get("Information")):
        _av_quota = True
    if not ts:
        msg = (
            (data.get("Note") or data.get("Information") or data.get("Error Message") or "unexpected payload")
            if isinstance(data, dict)
            else "unexpected payload"
        )
        print(f"    ! Alpha Vantage no data for {symbol}: {_redact(msg, key)[:90]}", file=sys.stderr)
        return pd.DataFrame(columns=["Close", "Volume"])
    rows: dict[date, tuple[float, float]] = {}
    for ds, bar in ts.items():
        try:
            d = pd.to_datetime(ds).date()
        except (ValueError, TypeError):
            continue
        if d < start or d > end:
            continue
        try:
            close = float(bar["4. close"])
        except (ValueError, TypeError, KeyError):
            continue
        try:
            vol = float(bar.get("5. volume") or 0.0)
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
