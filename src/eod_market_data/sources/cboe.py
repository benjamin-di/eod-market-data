"""Official Cboe volatility index daily history CSV source (VIX, VXN, SKEW, VVIX; stdlib only)."""

from __future__ import annotations

import csv
import io
import math
from datetime import date, datetime

from ..models import Bar, Batch, ProviderSchemaError, ValidationError
from .base import FetchTask, RowAudit, http_get_bytes, sha256_bytes

CBOE_INDICES: dict[str, str] = {
    "VIX": "VIX_History.csv",
    "VIX3M": "VIX3M_History.csv",
    "VXN": "VXN_History.csv",
    "RVX": "RVX_History.csv",
    "SKEW": "SKEW_History.csv",
    "VVIX": "VVIX_History.csv",
    "OVX": "OVX_History.csv",
    "GVZ": "GVZ_History.csv",
}


def _opt_pos(raw: str | None) -> float | None:
    if raw is None or not raw.strip():
        return None
    val = float(raw.strip())
    return val if math.isfinite(val) and val > 0 else None


def parse_cboe_index_csv(
    text: str,
    instrument_id: str,
    *,
    start: date | None = None,
    end: date | None = None,
    payload_sha256: str = "",
) -> Batch:
    """Parse Cboe daily volatility index CSV into `eod_bars` (`basis='unadjusted'`)."""
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    if not reader.fieldnames or "DATE" not in reader.fieldnames:
        raise ProviderSchemaError("Cboe index CSV missing DATE column")
    close_col = next((c for c in ("CLOSE", "SKEW", "VVIX", "OVX", "GVZ") if c in reader.fieldnames), None)
    if close_col is None:
        raise ProviderSchemaError(f"Cboe index CSV missing close column: {reader.fieldnames!r}")

    bars: list[Bar] = []
    audit = RowAudit()
    for row in reader:
        raw_d = (row.get("DATE") or "").strip()
        if not raw_d:
            continue
        try:
            d = datetime.strptime(raw_d, "%m/%d/%Y").date()
        except ValueError:
            d = date.fromisoformat(raw_d[:10])
        if (start and d < start) or (end and d > end):
            audit.understood += 1
            continue
        close = audit.number(row.get(close_col), positive=True)
        if close is None:
            continue
        open_v = _opt_pos(row.get("OPEN"))
        high_v = _opt_pos(row.get("HIGH"))
        low_v = _opt_pos(row.get("LOW"))
        if high_v is not None and close > high_v:
            high_v = close
        if low_v is not None and close < low_v:
            low_v = close
        bars.append(
            Bar(
                instrument_id=instrument_id,
                trade_date=d,
                provider="cboe",
                open=open_v,
                high=high_v,
                low=low_v,
                close=close,
                volume=None,
                basis="unadjusted",
            )
        )
    if not bars:
        raise audit.empty_error(f"Cboe CSV returned no observations for {instrument_id}")
    bars.sort(key=lambda b: b.trade_date)
    return Batch(source="cboe", bars=tuple(bars), payload_sha256=payload_sha256)


class CboeIndexSource:
    """Official Cboe volatility index CSV PullSource (`VIX`, `VXN`, `SKEW`, `VVIX`)."""

    name = "cboe"
    basis = "unadjusted"
    granularity = "symbol_range"

    def __init__(self, *, get_bytes=http_get_bytes) -> None:
        self._get_bytes = get_bytes

    def fetch(self, task: FetchTask) -> Batch:
        bars: list[Bar] = []
        last_hash = ""
        for tgt in task.targets:
            sym = tgt.symbol.strip().upper().lstrip("^")
            fname = CBOE_INDICES.get(sym)
            if not fname:
                raise ValidationError(f"Unsupported Cboe index: {sym!r} (choose from {sorted(CBOE_INDICES)})")
            url = f"https://cdn.cboe.com/api/global/us_indices/daily_prices/{fname}"
            raw = self._get_bytes(url, timeout=20.0)
            last_hash = sha256_bytes(raw)
            batch = parse_cboe_index_csv(
                raw.decode("utf-8", "replace"),
                tgt.instrument_id,
                start=task.start_date,
                end=task.end_date,
                payload_sha256=last_hash,
            )
            bars.extend(batch.bars)
        return Batch(source=self.name, bars=tuple(bars), payload_sha256=last_hash)
