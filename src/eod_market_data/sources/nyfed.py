"""Official NY Fed reference rate source (SOFR, EFFR, OBFR, BGCR, TGCR; stdlib only)."""

from __future__ import annotations

import json
import math
from datetime import date

from ..models import Batch, Point, ProviderSchemaError, ValidationError
from .base import FetchTask, http_get_bytes, sha256_bytes

NYFED_RATES: dict[str, str] = {
    "SOFR": "secured/sofr",
    "BGCR": "secured/bgcr",
    "TGCR": "secured/tgcr",
    "EFFR": "unsecured/effr",
    "OBFR": "unsecured/obfr",
}


def parse_nyfed_rates(
    payload: dict,
    *,
    rate_type: str,
    start: date | None = None,
    end: date | None = None,
    payload_sha256: str = "",
) -> Batch:
    """Parse NY Fed reference-rate JSON into `eod_points` (`field='yield_pct'`, decimal)."""
    if not isinstance(payload, dict) or not isinstance(payload.get("refRates"), list):
        raise ProviderSchemaError("NY Fed payload missing refRates list")
    expected = rate_type.strip().upper()
    points: list[Point] = []
    for row in payload["refRates"]:
        if not isinstance(row, dict):
            continue
        if str(row.get("type", "")).upper() != expected:
            continue
        raw_date = str(row.get("effectiveDate") or "").strip()
        raw_rate = row.get("percentRate")
        if not raw_date or raw_rate is None or isinstance(raw_rate, bool):
            continue
        d = date.fromisoformat(raw_date[:10])
        if start and d < start:
            continue
        if end and d > end:
            continue
        val = float(raw_rate)
        if not math.isfinite(val):
            raise ProviderSchemaError(f"Non-finite NY Fed rate: {raw_rate!r}")
        points.append(
            Point(
                series_id=f"NYFED:{expected}",
                trade_date=d,
                provider="nyfed",
                field="yield_pct",
                value=val / 100.0,
            )
        )
    if not points:
        raise ProviderSchemaError(f"NY Fed returned no {expected} observations")
    return Batch(source="nyfed", points=tuple(points), payload_sha256=payload_sha256)


class NyFedRatesSource:
    """Official NY Fed reference rates PullSource (`SOFR`, `EFFR`, `OBFR`, `BGCR`, `TGCR`)."""

    name = "nyfed"
    basis = "unadjusted"
    granularity = "symbol_range"

    def __init__(self, *, get_bytes=http_get_bytes) -> None:
        self._get_bytes = get_bytes

    def fetch(self, task: FetchTask) -> Batch:
        all_points: list[Point] = []
        last_hash = ""
        for tgt in task.targets:
            code = tgt.symbol.strip().upper()
            path = NYFED_RATES.get(code)
            if not path:
                raise ValidationError(f"Unsupported NY Fed rate: {code!r} (choose from {sorted(NYFED_RATES)})")
            url = (
                f"https://markets.newyorkfed.org/api/rates/{path}/search.json"
                f"?startDate={task.start_date.isoformat()}&endDate={task.end_date.isoformat()}"
            )
            raw = self._get_bytes(url, headers={"Accept": "application/json"}, timeout=20.0)
            last_hash = sha256_bytes(raw)
            batch = parse_nyfed_rates(
                json.loads(raw.decode("utf-8")),
                rate_type=code,
                start=task.start_date,
                end=task.end_date,
                payload_sha256=last_hash,
            )
            all_points.extend(batch.points)
        return Batch(source=self.name, points=tuple(all_points), payload_sha256=last_hash)
