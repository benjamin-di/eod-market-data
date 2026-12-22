"""Official BIS WS_XRU daily FX rates source (~60+ USD/XXX pairs; stdlib only)."""

from __future__ import annotations

import csv
import io
from datetime import date

from ..models import Batch, Point, ProviderNoDataError, ProviderSchemaError, ProviderUnavailableError, ValidationError
from .base import FetchTask, RowAudit, http_get_bytes, sha256_bytes

BIS_FX_URL = (
    "https://stats.bis.org/api/v2/data/dataflow/BIS/WS_XRU/1.0/D...A?startPeriod={start}&endPeriod={end}&format=csv"
)
_WILDCARD_TARGETS = frozenset({"", "*", "ALL", "USD/*", "USD/ALL"})


def _parse_bis_target_ccy(symbol: str) -> str | None:
    sym = symbol.strip().upper().replace("=X", "")
    if sym in _WILDCARD_TARGETS:
        return None
    if "/" in sym:
        base, quote = sym.split("/", 1)
    elif len(sym) == 6 and sym.startswith("USD"):
        base, quote = sym[:3], sym[3:]
    elif len(sym) == 3 and sym.isalpha():
        base, quote = "USD", sym
    else:
        raise ValidationError(f"Unsupported BIS FX symbol: {symbol!r}")
    if base != "USD" or len(quote) != 3 or not quote.isalpha() or quote == "USD":
        raise ValidationError(f"BIS WS_XRU requires USD/XXX pair, got {symbol!r}")
    return quote


def parse_bis_fx_csv(
    text: str,
    *,
    currencies: set[str] | None = None,
    start: date | None = None,
    end: date | None = None,
    payload_sha256: str = "",
) -> Batch:
    """Parse BIS SDMX CSV (`WS_XRU/1.0/D...A`) into `USD/{CCY}` `fx_rate` points (units of CCY per 1 USD)."""
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    fieldnames = set(reader.fieldnames or ())
    if not {"CURRENCY", "TIME_PERIOD", "OBS_VALUE"} <= fieldnames:
        raise ProviderSchemaError("BIS WS_XRU CSV missing required CURRENCY/TIME_PERIOD/OBS_VALUE columns")
    allowed = {c.strip().upper() for c in currencies} if currencies else None
    points: list[Point] = []
    audit = RowAudit()
    seen: set[tuple[str, date]] = set()
    seen_row = False
    for row in reader:
        seen_row = True
        raw_ccy = (row.get("CURRENCY") or "").strip()
        ccy = raw_ccy.split(":", 1)[0].strip().upper()
        if len(ccy) != 3 or not ccy.isalpha() or ccy == "USD":
            continue
        if allowed is not None and ccy not in allowed:
            audit.understood += 1
            continue
        raw_d = (row.get("TIME_PERIOD") or "").strip()
        if not raw_d:
            continue
        try:
            d = date.fromisoformat(raw_d[:10])
        except ValueError:
            continue
        if (start and d < start) or (end and d > end):
            audit.understood += 1
            continue
        val = audit.number(row.get("OBS_VALUE"), positive=True)
        if val is None:
            continue
        key = (ccy, d)
        if key in seen:
            continue
        seen.add(key)
        points.append(Point(series_id=f"USD/{ccy}", trade_date=d, provider="bis", field="fx_rate", value=val))
    if not points:
        raise audit.empty_error("BIS WS_XRU CSV returned no observations in requested range", nothing_sent=not seen_row)
    return Batch(source="bis", points=tuple(points), payload_sha256=payload_sha256)


class BisFxSource:
    """Zero-dependency stdlib BIS daily FX rates (`WS_XRU/1.0/D...A`, units of CCY per 1 USD)."""

    name = "bis"
    basis = "unadjusted"
    granularity = "symbol_batch"

    def __init__(self, *, get_bytes=http_get_bytes) -> None:
        self._get_bytes = get_bytes

    def fetch(self, task: FetchTask) -> Batch:
        requested: set[str] | None = None
        if task.targets:
            ccys: set[str] = set()
            is_bulk = False
            for tgt in task.targets:
                parsed = _parse_bis_target_ccy(tgt.symbol)
                if parsed is None:
                    is_bulk = True
                    break
                ccys.add(parsed)
            if not is_bulk and ccys:
                requested = ccys
        url = BIS_FX_URL.format(start=task.start_date.isoformat(), end=task.end_date.isoformat())
        try:
            raw = self._get_bytes(url, headers={"Accept": "text/csv"}, timeout=30.0)
        except ProviderUnavailableError as exc:
            if exc.status_code == 404:  # SDMX answers "no results found" with 404
                raise ProviderNoDataError(
                    f"BIS has not published {task.start_date.isoformat()}..{task.end_date.isoformat()} yet"
                ) from None
            raise
        return parse_bis_fx_csv(
            raw.decode("utf-8", "replace"),
            currencies=requested,
            start=task.start_date,
            end=task.end_date,
            payload_sha256=sha256_bytes(raw),
        )
