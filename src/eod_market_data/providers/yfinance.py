"""Yahoo Finance (yfinance) daily price, FX, dividend, and split fetchers."""

from __future__ import annotations

import math
import sys
import time
from datetime import date, timedelta

import pandas as pd
import yfinance as yf

FETCH_RETRIES = 3
FETCH_BACKOFF_SEC = 1.5


def _yf_download_once(yf_ticker: str, start: date, end: date):
    return yf.download(
        yf_ticker,
        start=start.isoformat(),
        end=(end + timedelta(days=1)).isoformat(),  # end is exclusive
        progress=False,
        auto_adjust=False,
        actions=True,
    )


def fetch_prices(yf_ticker: str, start: date, end: date) -> pd.DataFrame:
    """Fetch daily closes from yfinance. Returns DataFrame indexed by date with Close and Volume."""
    if start > end:
        return pd.DataFrame(columns=["Close", "Volume"])
    df = None
    for attempt in range(1, FETCH_RETRIES + 1):
        try:
            df = _yf_download_once(yf_ticker, start, end)
            break
        except Exception as exc:
            df = None
            if attempt == FETCH_RETRIES:
                print(f"    ! fetch error for {yf_ticker} after {attempt} attempts: {exc}", file=sys.stderr)
            else:
                time.sleep(FETCH_BACKOFF_SEC * attempt)
    if df is None or len(df) == 0:
        return pd.DataFrame(columns=["Close", "Volume"])
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    out = pd.DataFrame(
        {
            "Close": df["Close"].astype(float),
            "Volume": df["Volume"].astype(float) if "Volume" in df.columns else 0.0,
        }
    )
    if "Stock Splits" in df.columns:
        out["Stock Splits"] = df["Stock Splits"].fillna(0.0).astype(float)
    out.index = pd.to_datetime(out.index).date
    valid = out["Close"].map(lambda value: pd.notna(value) and math.isfinite(value) and value > 0)
    events = out["Stock Splits"].ne(0) if "Stock Splits" in out else False
    return out[valid | events]


def fetch_fx(pair: str, start: date, end: date) -> pd.Series:
    """Fetch a Yahoo FX close series (e.g. 'EURUSD=X' = USD per 1 EUR)."""
    if not pair or start > end:
        return pd.Series(dtype=float)
    df = fetch_prices(pair, start, end)
    return df["Close"]


def fx_base_per_local(fx_series: pd.Series, d: date) -> float | None:
    """Base currency per 1 local unit on `d`, falling back to the nearest prior fixing."""
    fx_val = fx_series.get(d)
    if fx_val is None or pd.isna(fx_val):
        prior = fx_series[fx_series.index <= d]
        fx_val = prior.iloc[-1] if len(prior) else None
    if fx_val is None or pd.isna(fx_val):
        return None
    return 1.0 / float(fx_val)


def fetch_dividends(yf_ticker: str, start: date, end: date) -> pd.DataFrame:
    """Gross per-share cash dividends from yfinance indexed by ex-date."""
    if start > end:
        return pd.DataFrame(columns=["Amount"])
    try:
        series = yf.Ticker(yf_ticker).dividends
    except Exception as exc:
        print(f"    ! dividend fetch error for {yf_ticker}: {exc}", file=sys.stderr)
        return pd.DataFrame(columns=["Amount"])
    if series is None or len(series) == 0:
        return pd.DataFrame(columns=["Amount"])
    rows: dict[date, float] = {}
    for ix, val in series.items():
        d = ix.date() if hasattr(ix, "date") else pd.to_datetime(ix).date()
        if val and val > 0 and start <= d <= end:
            rows[d] = float(val)
    if not rows:
        return pd.DataFrame(columns=["Amount"])
    items = sorted(rows.items())
    return pd.DataFrame({"Amount": [a for _, a in items]}, index=[d for d, _ in items])


def fetch_splits(yf_ticker: str) -> set[date] | None:
    """Return split event dates from yfinance, or None if unavailable (fail closed)."""
    if not yf_ticker:
        return set()
    try:
        series = yf.Ticker(yf_ticker).splits
    except Exception:
        return None
    if series is None:
        return None
    if len(series) == 0:
        return set()
    return {
        (ix.date() if hasattr(ix, "date") else pd.to_datetime(ix).date())
        for ix, val in series.items()
        if pd.notna(val) and float(val) != 0.0
    }
