"""Config-driven security universe and YAML loader."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

import yaml


@dataclass
class Security:
    isin: str
    bloomberg: str
    name: str
    asset_class: str
    currency: str
    yf_ticker: str | None = None
    fx_pair: str = ""
    price_divisor: float = 1.0
    notes: str = ""
    av_symbol: str | None = None
    lse: dict[str, Any] | None = None
    exchange_close: dict[str, Any] | None = None
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class UniverseConfig:
    securities: list[Security]
    base_currency: str = "EUR"
    start_date: date | None = None
    ytd_anchor: date | None = None


def load_universe(path: str | Path) -> UniverseConfig:
    """Load a YAML universe definition (`base_currency`, `start_date`, `ytd_anchor`, `securities`)."""
    raw = yaml.safe_load(Path(path).read_text()) or {}
    if not isinstance(raw, dict):
        raise ValueError("Universe configuration must be a YAML mapping")
    base_currency = str(raw.get("base_currency") or "EUR").upper()
    start_raw = raw.get("start_date")
    anchor_raw = raw.get("ytd_anchor")
    start_date = date.fromisoformat(str(start_raw)) if start_raw else None
    ytd_anchor = date.fromisoformat(str(anchor_raw)) if anchor_raw else None

    known_fields = {
        "isin",
        "bloomberg",
        "name",
        "asset_class",
        "currency",
        "yf_ticker",
        "fx_pair",
        "price_divisor",
        "notes",
        "av_symbol",
        "lse",
        "exchange_close",
    }
    securities: list[Security] = []
    for row in raw.get("securities") or []:
        if not isinstance(row, dict):
            raise ValueError("Each security entry must be a mapping")
        extra = {k: v for k, v in row.items() if k not in known_fields}
        securities.append(
            Security(
                isin=str(row["isin"]),
                bloomberg=str(row["bloomberg"]),
                name=str(row["name"]),
                asset_class=str(row.get("asset_class") or "Equity"),
                currency=str(row["currency"]),
                yf_ticker=row.get("yf_ticker"),
                fx_pair=str(row.get("fx_pair") or ""),
                price_divisor=float(row.get("price_divisor") or 1.0),
                notes=str(row.get("notes") or ""),
                av_symbol=row.get("av_symbol"),
                lse=row.get("lse"),
                exchange_close=row.get("exchange_close"),
                extra=extra,
            )
        )
    return UniverseConfig(
        securities=securities,
        base_currency=base_currency,
        start_date=start_date,
        ytd_anchor=ytd_anchor,
    )
