"""Lossless stdlib bridge between v0.1 legacy 13-column CSV and v0.2 SQLite MarketDB."""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Sequence
from datetime import date
from fractions import Fraction
from pathlib import Path

from ._io import atomic_write
from .db import MarketDB
from .models import Bar, Batch, CorporateAction, Identifier, IngestResult, Instrument, Point
from .read import ReadStore

LEGACY_COLS = [
    "Date",
    "ISIN",
    "Ticker",
    "Bloomberg",
    "Name",
    "Asset class",
    "Currency",
    "Close local",
    "FX EUR/Local",
    "Close EUR",
    "Volume",
    "Source",
    "Price basis",
]

_SPLIT_RE = re.compile(
    r";\s*split event\s+([0-9]+(?:\.[0-9]+)?)(?:\s*\((adjusted|same-unit)\))?",
    re.IGNORECASE,
)


def _provider_slug(raw_source: str) -> tuple[str, str]:
    base = raw_source.split("; split event ")[0].strip()
    low = base.lower()
    if low.startswith("yfinance"):
        return ("yfinance", "split_adjusted")
    if low.startswith("lse"):
        return ("lse", "unadjusted")
    if low.startswith("hkex"):
        return ("hkex", "unadjusted")
    if low.startswith("euronext"):
        return ("euronext", "unadjusted")
    if low.startswith("nasdaq"):
        return ("nasdaq", "split_adjusted")
    if low.startswith("twelve data"):
        return ("twelvedata", "split_adjusted")
    if low.startswith("alpha vantage"):
        return ("alphavantage", "unadjusted")
    slug = re.sub(r"[^a-z0-9_]+", "_", low).strip("_") or "legacy"
    return (slug, "unadjusted")


def import_legacy_csv(db: MarketDB, path: str | Path, *, source: str = "legacy-csv") -> IngestResult:
    """Import a v0.1 13-column CSV into MarketDB (`instruments`, `identifiers`, `eod_bars`, `eod_points`, `actions`)."""
    src_path = Path(path)
    instruments: dict[str, Instrument] = {}
    identifiers: dict[tuple[str, str, str], Identifier] = {}
    bars: list[Bar] = []
    points: list[Point] = []
    actions: list[CorporateAction] = []

    with src_path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            raw_date = (row.get("Date") or "").strip()
            raw_close = (row.get("Close local") or "").strip()
            if not raw_date or not raw_close:
                continue
            d = date.fromisoformat(raw_date[:10])
            close_val = float(raw_close)
            asset_class = (row.get("Asset class") or "Equity").strip()
            ccy = (row.get("Currency") or "").strip().upper()
            isin = (row.get("ISIN") or "").strip()
            ticker = (row.get("Ticker") or "").strip()
            bbg = (row.get("Bloomberg") or "").strip()
            name = (row.get("Name") or "").strip()
            raw_src = (row.get("Source") or "legacy").strip()
            prov, basis = _provider_slug(raw_src)

            if asset_class.upper() == "FX":
                # Convert Yahoo-style BASECCY=X -> BASE/CCY
                clean = (ticker or bbg).replace("=X", "")
                series_id = f"{clean[:3]}/{clean[3:6]}" if len(clean) == 6 else (ticker or bbg)
                points.append(Point(series_id=series_id, trade_date=d, provider=prov, field="fx_rate", value=close_val))
                continue

            inst_id = bbg or ticker or isin
            if not inst_id:
                continue
            if inst_id not in instruments:
                instruments[inst_id] = Instrument(
                    instrument_id=inst_id,
                    kind=asset_class.lower().replace(" ", "_"),
                    price_unit="currency",
                    currency=ccy if len(ccy) == 3 else "",
                    name=name,
                )
            if isin:
                identifiers[(inst_id, "isin", "1900-01-01")] = Identifier(inst_id, "isin", isin)
            if ticker:
                identifiers[(inst_id, "ticker", "1900-01-01")] = Identifier(inst_id, "ticker", ticker)
            if bbg:
                identifiers[(inst_id, "bloomberg", "1900-01-01")] = Identifier(inst_id, "bloomberg", bbg)

            raw_vol = (row.get("Volume") or "").strip()
            vol: float | None = None
            if raw_vol and prov != "lse":
                v = float(raw_vol)
                if v >= 0:
                    vol = v
            bars.append(Bar(inst_id, d, prov, close_val, basis, volume=vol))

            m = _SPLIT_RE.search(raw_src)
            if m and m.group(2) is None:
                frac = Fraction(m.group(1)).limit_denominator(1000)
                actions.append(
                    CorporateAction(
                        instrument_id=inst_id,
                        action_date=d,
                        kind="split",
                        provider=prov,
                        ratio_num=frac.numerator,
                        ratio_den=frac.denominator,
                    )
                )

    return db.ingest(
        Batch(
            source=source,
            instruments=tuple(instruments.values()),
            identifiers=tuple(identifiers.values()),
            bars=tuple(bars),
            points=tuple(points),
            actions=tuple(actions),
        )
    )


def export_legacy_csv(
    store: ReadStore,
    dest: str | Path,
    *,
    base_currency: str = "EUR",
    providers: Sequence[str] | None = None,
) -> int:
    """Export MarketDB bars to a v0.1 13-column CSV with read-time FX conversion."""
    base = base_currency.upper()
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=LEGACY_COLS, lineterminator="\n")
    writer.writeheader()
    count = 0
    for inst in store.list_instruments():
        idents = {i.scheme: i.value for i in store.get_identifiers(inst.instrument_id)}
        bars = store.series(inst.instrument_id, providers=providers, adjustment="split")
        for b in bars:
            fx_base_per_local: float | None = None
            close_base: float | None = None
            if inst.currency == base:
                fx_base_per_local = 1.0
                close_base = b.close
            elif inst.currency:
                fx = store.fx_rate(base, inst.currency, b.trade_date)
                if fx is not None:
                    fx_base_per_local = 1.0 / fx[0]
                    close_base = b.close * fx_base_per_local
            writer.writerow(
                {
                    "Date": b.trade_date.isoformat(),
                    "ISIN": idents.get("isin", ""),
                    "Ticker": idents.get("ticker", ""),
                    "Bloomberg": idents.get("bloomberg", inst.instrument_id),
                    "Name": inst.name,
                    "Asset class": inst.kind.replace("_", " ").title(),
                    "Currency": inst.currency,
                    "Close local": b.close,
                    "FX EUR/Local": "" if fx_base_per_local is None else fx_base_per_local,
                    "Close EUR": "" if close_base is None else close_base,
                    "Volume": "" if b.volume is None else b.volume,
                    "Source": b.provider,
                    "Price basis": b.basis,
                }
            )
            count += 1
    atomic_write(Path(dest), buf.getvalue())
    return count
