"""Dated native London closes from the public LSE instrument endpoint."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pandas as pd
import requests
import yaml

from .. import calendar as market_calendar

ENDPOINT = "https://api.londonstockexchange.com/api/gw/lse/instruments/alldata/"
PRICE_BASIS = "XLON session close v1"


@dataclass(frozen=True)
class Listing:
    isin: str
    bloomberg: str
    currency: str
    tidm: str
    sedol: str
    segment: str
    quote_unit: str
    yahoo_close_compatible: bool = False

    def __post_init__(self) -> None:
        if not self.tidm or not self.tidm.isalnum():
            raise ValueError(f"Invalid LSE TIDM: {self.tidm!r}")

    @property
    def divisor(self) -> int:
        return 100 if self.quote_unit == "GBX" else 1

    @property
    def source(self) -> str:
        return f"LSE ({self.tidm})"


def mappings(path: str | Path) -> dict[tuple[str, str, str], Listing]:
    """Load explicit per-listing LSE opt-ins from a YAML instruments/universe file."""
    data = yaml.safe_load(Path(path).read_text()) or {}
    rows = data.get("instruments") or data.get("securities") or []
    result: dict[tuple[str, str, str], Listing] = {}
    for row in rows:
        config = row.get("lse")
        if not config:
            continue
        ccy = row.get("ccy") or row.get("currency")
        listing = Listing(row["isin"], row["bloomberg"], ccy, **config)
        if (
            not listing.tidm.isalnum()
            or not listing.sedol
            or not listing.segment
            or row.get("yf_ticker") != listing.tidm + ".L"
            or listing.bloomberg != listing.tidm + " LN"
            or listing.currency != ("GBP" if listing.quote_unit == "GBX" else listing.quote_unit)
        ):
            raise ValueError(f"Invalid LSE listing mapping: {listing.bloomberg}")
        key = (listing.isin, listing.bloomberg, listing.currency)
        if key in result:
            raise ValueError(f"Duplicate LSE listing mapping: {listing.bloomberg}")
        result[key] = listing
    return result


def parse_close(payload: dict, listing: Listing, session: date, *, now: datetime | None = None) -> dict:
    """Validate LSE instrument identity, session close timestamp, and positive finite price."""
    if not isinstance(payload, dict):
        raise ValueError("LSE response is not an instrument object")
    expected = dict(
        tidm=listing.tidm,
        isin=listing.isin,
        sedol=listing.sedol,
        currency=listing.quote_unit,
        segment=listing.segment,
    )
    if (
        any(payload.get(k) != v for k, v in expected.items())
        or payload.get("islse") is not True
        or payload.get("ismidprice") is not False
        or not str(payload.get("csm", "")).endswith(".LSEUK")
    ):
        raise ValueError("LSE instrument identity, venue or quote unit mismatch")
    stamp = datetime.fromisoformat(payload["lastclosedate"])
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    stamp = stamp.astimezone(UTC)
    now = now or datetime.now(UTC)
    if (
        stamp.date() != session
        or stamp > now
        or not market_calendar.is_session_for("XLON", session)
        or stamp < market_calendar.session_close_for("XLON", session)
    ):
        raise ValueError("LSE close is not the requested completed session")
    raw = payload["lastclose"]
    if isinstance(raw, bool):
        raise ValueError("Invalid LSE closing price")
    price = Decimal(str(raw))
    if not price.is_finite() or price <= 0:
        raise ValueError("Invalid LSE closing price")
    return {
        "Date": session,
        "Close": float(price),
        "Volume": 0.0,
        "Price basis": PRICE_BASIS,
        "Source": listing.source,
    }


def fetch_close(listing: Listing, session: date, *, get=None, now: datetime | None = None) -> dict:
    response = (get or requests.get)(ENDPOINT + listing.tidm, timeout=10, headers={"Accept": "application/json"})
    response.raise_for_status()
    return parse_close(response.json(), listing, session, now=now)


def classify_history(frame: pd.DataFrame, listings) -> pd.DataFrame:
    """Label established closing conventions without changing prices or Source."""
    out = frame.copy()
    if "Price basis" not in out:
        out["Price basis"] = ""
    out["Price basis"] = out["Price basis"].fillna("").astype(str)
    for listing in listings:
        sources = [listing.source]
        if listing.yahoo_close_compatible:
            sources.append(f"yfinance ({listing.tidm}.L)")
        native_source = out["Source"].astype(str).str.split("; split event ").str[0]
        mask = (
            (out["ISIN"] == listing.isin)
            & (out["Bloomberg"] == listing.bloomberg)
            & (out["Currency"] == listing.currency)
            & (out["Ticker"] == listing.tidm + ".L")
            & native_source.isin(sources)
            & out["Price basis"].fillna("").isin(["", PRICE_BASIS])
        )
        out.loc[mask, "Price basis"] = PRICE_BASIS
    return out


def quote_basis(
    row: dict,
    *,
    nasdaq_listings: dict[tuple[str, str], str] | None = None,
    hkex_listings: dict[tuple[str, str, str], str] | None = None,
) -> str:
    """Return canonical economic quote basis key; unknown rows remain strict on raw Source."""
    basis = row.get("Price basis")
    if basis is None or pd.isna(basis) or not str(basis).strip():
        basis = row["Source"]
        ticker = str(row.get("Ticker", ""))
        sources = {
            f"yfinance ({ticker})",
            f"Twelve Data ({ticker}) [gap-fill]",
            f"Alpha Vantage ({ticker}) [gap-fill]",
        }
        if nasdaq_listings:
            extra = nasdaq_listings.get((ticker, str(row.get("ISIN", ""))))
            if extra:
                sources.add(extra)
        if (
            ticker
            and ticker.isalnum()
            and row["Bloomberg"] == ticker + " US"
            and row["Currency"] == "USD"
            and row.get("Asset class") in ("Equity", "Equity ETF")
            and basis in sources
        ):
            basis = "US native session close v1"
        if hkex_listings:
            hk_source = hkex_listings.get((ticker, str(row.get("ISIN", "")), str(row.get("Bloomberg", ""))))
            if (
                hk_source
                and row["Currency"] == "HKD"
                and row.get("Asset class") == "Equity"
                and basis in {f"yfinance ({ticker})", hk_source}
            ):
                basis = "XHKG native session close v1"
    return f"{basis}:{row['Bloomberg']}:{row['Currency']}"
