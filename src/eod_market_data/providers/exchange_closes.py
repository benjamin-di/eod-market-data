"""Config-driven Nasdaq historical JSON and HKEX Daily Quotations closing-price backups."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from html import unescape
from urllib.parse import urlencode

from .. import calendar as market_calendar

_SAFE_SYMBOL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,15}$")


@dataclass(frozen=True)
class Listing:
    isin: str
    bloomberg: str
    ticker: str
    currency: str
    provider: str
    symbol: str
    calendar: str
    name: str

    def __post_init__(self) -> None:
        if not _SAFE_SYMBOL_RE.fullmatch(self.symbol):
            raise ValueError(f"Invalid exchange symbol: {self.symbol!r}")

    @property
    def source(self) -> str:
        return f"{self.provider} ({self.symbol}) [gap-fill]"


def listing_for(sec, listings: tuple[Listing, ...] | list[Listing]) -> Listing | None:
    """Match a Security against an explicit list of reviewed exchange-close listings."""
    return next(
        (
            line
            for line in listings
            if (sec.isin, sec.bloomberg, sec.yf_ticker, sec.currency, sec.asset_class, sec.price_divisor)
            == (line.isin, line.bloomberg, line.ticker, line.currency, "Equity", 1.0)
        ),
        None,
    )


def _completed(listing: Listing, session: date, now: datetime | None = None) -> None:
    now = now or datetime.now(UTC)
    if (
        now.tzinfo is None
        or not market_calendar.is_session_for(listing.calendar, session)
        or now < market_calendar.session_close_for(listing.calendar, session) + timedelta(minutes=15)
    ):
        raise ValueError("Not a completed exchange session")


def _number(raw: object, *, positive: bool = True) -> float:
    if isinstance(raw, bool) or not isinstance(raw, str) or not re.fullmatch(r"\d+(?:,\d{3})*(?:\.\d+)?", raw):
        raise ValueError("Invalid exchange number")
    value = float(raw.replace(",", ""))
    if not math.isfinite(value) or (value <= 0 if positive else value < 0):
        raise ValueError("Invalid exchange number")
    return value


def _observation(listing: Listing, session: date, close: float, volume: float) -> dict:
    if volume != int(volume):
        raise ValueError("Non-integer share volume")
    return {"Date": session, "Close": close, "Volume": volume, "Source": listing.source}


def parse_nasdaq(payload: dict, listing: Listing, session: date, *, now: datetime | None = None) -> dict:
    _completed(listing, session, now)
    if listing.provider != "Nasdaq" or listing.currency != "USD":
        raise ValueError("Unsupported Nasdaq mapping")
    if (
        not isinstance(payload, dict)
        or not isinstance(payload.get("status"), dict)
        or payload["status"].get("rCode") != 200
    ):
        raise ValueError("Nasdaq application error")
    data = payload.get("data") or {}
    if not isinstance(data, dict):
        raise ValueError("Nasdaq data is not an object")
    table = data.get("tradesTable") or {}
    if not isinstance(table, dict):
        raise ValueError("Nasdaq table is not an object")
    headers = table.get("headers") or {}
    if (
        not isinstance(headers, dict)
        or data.get("symbol") != listing.symbol
        or any(headers.get(k) != v for k, v in {"date": "Date", "close": "Close/Last", "volume": "Volume"}.items())
    ):
        raise ValueError("Nasdaq identity or historical-table schema mismatch")
    records = table.get("rows") or []
    if not isinstance(records, list) or any(not isinstance(r, dict) for r in records):
        raise ValueError("Nasdaq rows are not records")
    rows = [r for r in records if datetime.strptime(r["date"], "%m/%d/%Y").date() == session]
    if len(rows) != 1:
        raise ValueError("Nasdaq missing or duplicate requested session")
    row = rows[0]
    price = row["close"]
    if not isinstance(price, str) or not price.startswith("$"):
        raise ValueError("Nasdaq USD quote unit missing")
    return _observation(listing, session, _number(price[1:]), _number(row["volume"]))


def parse_hkex(text: str, listing: Listing, session: date, *, now: datetime | None = None) -> dict:
    _completed(listing, session, now)
    if listing.provider != "HKEX" or listing.currency != "HKD":
        raise ValueError("Unsupported HKEX mapping")
    section = re.search(r'<a\s+name\s*=\s*"quotations"\s*>QUOTATIONS</a>(.*?)<a\s+name\s*=\s*"sales_all"', text, re.S)
    stamp = re.search(r"DATE:\s*(\d{2} [A-Z]{3} \d{4})\s*\(", text)
    if (
        not stamp
        or datetime.strptime(stamp[1], "%d %b %Y").date() != session
        or "THE STOCK EXCHANGE OF HONG KONG LIMITED" not in text
        or not section
    ):
        raise ValueError("HKEX report identity, date or section mismatch")
    lines = unescape(re.sub(r"<[^>]+>", "", section[1])).splitlines()
    heading = " ".join(" ".join(lines[:6]).split())
    if "CUR PRV.CLO./ ASK/ HIGH/ SHARES TRADED/ CLOSING BID LOW TURNOVER ($)" not in heading:
        raise ValueError("HKEX quotation column schema changed")
    matches = [
        (i, re.fullmatch(r"\s*\*?\s*(\d+)\s+(.+?)\s+([A-Z]{3})\s+(.+?)\s*", line)) for i, line in enumerate(lines)
    ]
    matches = [(i, m) for i, m in matches if m and int(m[1]) == int(listing.symbol)]
    if len(matches) != 1:
        raise ValueError("HKEX missing or duplicate stock code")
    i, match = matches[0]
    if match[2].strip() != listing.name or match[3] != listing.currency:
        raise ValueError("HKEX stock name or currency mismatch")
    first = match[4].split()
    second = lines[i + 1].split()
    if len(first) != 4 or len(second) != 4 or not lines[i + 1].startswith(" " * 20):
        raise ValueError("HKEX suspended stock or malformed two-line quotation")
    close, volume = _number(second[0]), _number(first[3])
    high, low = _number(first[2]), _number(second[2])
    if not low <= close <= high:
        raise ValueError("HKEX close outside day's trading range")
    return _observation(listing, session, close, volume)


def fetch_close(listing: Listing, session: date, *, get_bytes, now: datetime | None = None) -> dict:
    _completed(listing, session, now)
    if not _SAFE_SYMBOL_RE.fullmatch(listing.symbol):
        raise ValueError(f"Invalid exchange symbol: {listing.symbol!r}")
    if listing.provider == "Nasdaq":
        query = urlencode(
            dict(
                assetclass="stocks",
                fromdate=(session - timedelta(days=1)).isoformat(),
                todate=session.isoformat(),
                limit=10,
            )
        )
        url = f"https://api.nasdaq.com/api/quote/{listing.symbol}/historical?{query}"
        headers = {
            "User-Agent": "Mozilla/5.0",
            "Accept": "application/json",
            "Referer": "https://www.nasdaq.com/",
            "Origin": "https://www.nasdaq.com",
        }
        raw = get_bytes(url, headers, retries=2, timeout=20)
        return parse_nasdaq(json.loads(raw), listing, session, now=now)
    if listing.provider == "HKEX":
        url = f"https://www.hkex.com.hk/eng/stat/smstat/dayquot/d{session:%y%m%d}e.htm"
        raw = get_bytes(url, {"User-Agent": "Mozilla/5.0", "Accept": "text/html"}, retries=2, timeout=30)
        return parse_hkex(raw.decode("latin-1"), listing, session, now=now)
    raise ValueError("Unsupported exchange close provider")
