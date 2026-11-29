"""Official US Treasury daily par-yield curve CSV fetcher."""

from __future__ import annotations

import csv
import io
import time
import urllib.request
from datetime import date, datetime

DEFAULT_USER_AGENT = "eod-market-data/0.1"
_HTTP_HEADERS = {"User-Agent": DEFAULT_USER_AGENT, "Accept-Language": "en-GB,en;q=0.9"}

TREASURY_CSV_URL = (
    "https://home.treasury.gov/resource-center/data-chart-center/"
    "interest-rates/daily-treasury-rates.csv/{year}/all"
    "?type=daily_treasury_yield_curve&_format=csv"
)

TREASURY_TENOR_YEARS: dict[str, float] = {
    "1 Mo": 1 / 12,
    "3 Mo": 0.25,
    "6 Mo": 0.50,
    "1 Yr": 1.00,
    "2 Yr": 2.00,
    "3 Yr": 3.00,
    "5 Yr": 5.00,
    "7 Yr": 7.00,
    "10 Yr": 10.00,
    "20 Yr": 20.00,
    "30 Yr": 30.00,
}


def _http_get(url: str, retries: int = 3, timeout: int = 20, *, headers: dict[str, str] | None = None) -> bytes:
    if not url.startswith("https://"):
        raise ValueError("Treasury fetcher requires an https:// URL")
    last_err: Exception | None = None
    req_headers = headers or _HTTP_HEADERS
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=req_headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:
            last_err = exc
            if attempt < retries - 1:
                time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"HTTP GET failed after {retries} tries: {url} ({last_err})")


def fetch_treasury_history(asof: date | None = None) -> dict[date, dict[str, float]]:
    """Official dated par yields (decimal), including the previous year at January rollover."""
    asof = asof or date.today()
    observations: dict[date, dict[str, float]] = {}
    years = (asof.year - 1, asof.year) if asof.month == 1 else (asof.year,)
    for year in years:
        raw = _http_get(TREASURY_CSV_URL.format(year=year)).decode()
        for row in csv.DictReader(io.StringIO(raw)):
            d = datetime.strptime(row["Date"], "%m/%d/%Y").date()
            if d > asof:
                continue
            curve = {
                f"{tenor_yr:.4f}": float(row[label]) / 100.0
                for label, tenor_yr in TREASURY_TENOR_YEARS.items()
                if row.get(label, "").strip()
            }
            if len(curve) >= 4:
                observations[d] = curve
    if not observations:
        raise RuntimeError(f"Treasury returned no dated curves on or before {asof}")
    return observations


def fetch_treasury_curve(asof: date | None = None) -> tuple[dict[str, float], date]:
    observations = fetch_treasury_history(asof)
    latest = max(observations)
    return observations[latest], latest


def treasury_by_label(asof: date | None = None) -> tuple[dict[str, float], date]:
    """US Treasury curve keyed by tenor label ('1M', '3M', ..., '30Y') -> decimal."""
    by_years, curve_date = fetch_treasury_curve(asof)
    label_for = {
        f"{1 / 12:.4f}": "1M",
        "0.2500": "3M",
        "0.5000": "6M",
        "1.0000": "1Y",
        "2.0000": "2Y",
        "3.0000": "3Y",
        "5.0000": "5Y",
        "7.0000": "7Y",
        "10.0000": "10Y",
        "20.0000": "20Y",
        "30.0000": "30Y",
    }
    return ({label_for[k]: v for k, v in by_years.items() if k in label_for}, curve_date)
