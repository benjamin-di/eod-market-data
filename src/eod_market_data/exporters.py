"""Streaming CSV and JSON exporters over ReadStore (stdlib only; Arrow/Parquet-ready)."""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Iterator, Sequence
from datetime import date
from pathlib import Path
from typing import Any

from ._io import atomic_write
from .read import ReadStore

BAR_EXPORT_COLS = [
    "instrument_id",
    "trade_date",
    "provider",
    "basis",
    "currency",
    "price_unit",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "is_final",
    "adjustment_mode",
]


def iter_bars(
    store: ReadStore,
    *,
    instrument_ids: Sequence[str] | None = None,
    start: date | None = None,
    end: date | None = None,
    providers: Sequence[str] | None = None,
    adjustment: str = "split",
) -> Iterator[dict[str, Any]]:
    """Yield resolved bar dicts across instruments in deterministic order."""
    ids = list(instrument_ids) if instrument_ids is not None else [i.instrument_id for i in store.list_instruments()]
    for iid in ids:
        for bar in store.series(iid, start=start, end=end, providers=providers, adjustment=adjustment):
            yield {
                "instrument_id": bar.instrument_id,
                "trade_date": bar.trade_date.isoformat(),
                "provider": bar.provider,
                "basis": bar.basis,
                "currency": bar.currency,
                "price_unit": bar.price_unit,
                "open": bar.open,
                "high": bar.high,
                "low": bar.low,
                "close": bar.close,
                "volume": bar.volume,
                "is_final": bar.is_final,
                "adjustment_mode": bar.adjustment_mode,
            }


def export_csv(
    store: ReadStore,
    dest: str | Path,
    *,
    instrument_ids: Sequence[str] | None = None,
    start: date | None = None,
    end: date | None = None,
    providers: Sequence[str] | None = None,
    adjustment: str = "split",
) -> int:
    """Export resolved bars to a canonical UTF-8 CSV file."""
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=BAR_EXPORT_COLS, lineterminator="\n")
    writer.writeheader()
    count = 0
    for row in iter_bars(
        store,
        instrument_ids=instrument_ids,
        start=start,
        end=end,
        providers=providers,
        adjustment=adjustment,
    ):
        writer.writerow({k: ("" if v is None else v) for k, v in row.items()})
        count += 1
    atomic_write(Path(dest), buf.getvalue())
    return count


def export_json(
    store: ReadStore,
    dest: str | Path,
    *,
    instrument_ids: Sequence[str] | None = None,
    start: date | None = None,
    end: date | None = None,
    providers: Sequence[str] | None = None,
    adjustment: str = "split",
) -> int:
    """Export resolved bars to a JSON array file."""
    rows = list(
        iter_bars(
            store,
            instrument_ids=instrument_ids,
            start=start,
            end=end,
            providers=providers,
            adjustment=adjustment,
        )
    )
    atomic_write(Path(dest), json.dumps(rows, indent=2, allow_nan=False) + "\n")
    return len(rows)
