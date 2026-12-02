"""Official US Treasury daily par-yield curve CSV source (all tenors into eod_points, stdlib only)."""

from __future__ import annotations

import csv
import io
from datetime import date, datetime

from ..models import Batch, Point, ProviderSchemaError
from .base import FetchTask, http_get_bytes, sha256_bytes

TREASURY_CSV_URL = (
    "https://home.treasury.gov/resource-center/data-chart-center/"
    "interest-rates/daily-treasury-rate-archives/par-yield-curve-rates-{year}.csv"
)

TENOR_LABEL_MAP: dict[str, str] = {
    "1 Mo": "1M",
    "1.5 Mo": "1.5M",
    "1.5 Month": "1.5M",
    "2 Mo": "2M",
    "3 Mo": "3M",
    "4 Mo": "4M",
    "6 Mo": "6M",
    "1 Yr": "1Y",
    "2 Yr": "2Y",
    "3 Yr": "3Y",
    "5 Yr": "5Y",
    "7 Yr": "7Y",
    "10 Yr": "10Y",
    "20 Yr": "20Y",
    "30 Yr": "30Y",
}


def parse_treasury_csv(
    text: str,
    *,
    curve_id: str = "UST_PAR",
    start: date | None = None,
    end: date | None = None,
    payload_sha256: str = "",
) -> Batch:
    """Parse US Treasury daily par-yield CSV into `eod_points` (`field='yield_pct'`, decimal)."""
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    if not reader.fieldnames or "Date" not in reader.fieldnames:
        raise ProviderSchemaError("US Treasury CSV missing Date column")
    points: list[Point] = []
    for row in reader:
        raw_date = (row.get("Date") or "").strip()
        if not raw_date:
            continue
        d = datetime.strptime(raw_date, "%m/%d/%Y").date()
        if start and d < start:
            continue
        if end and d > end:
            continue
        for col, tenor in TENOR_LABEL_MAP.items():
            raw_val = (row.get(col) or "").strip()
            if not raw_val:
                continue
            points.append(
                Point(
                    series_id=f"{curve_id}:{tenor}",
                    trade_date=d,
                    provider="treasury",
                    field="yield_pct",
                    value=float(raw_val) / 100.0,
                )
            )
    if not points:
        raise ProviderSchemaError("US Treasury CSV returned no yield observations")
    return Batch(source="treasury", points=tuple(points), payload_sha256=payload_sha256)


class TreasurySource:
    """Official US Treasury par-yield curve PullSource."""

    name = "treasury"
    basis = "unadjusted"
    granularity = "symbol_batch"

    def __init__(self, *, curve_id: str = "UST_PAR", get_bytes=http_get_bytes) -> None:
        self.curve_id = curve_id
        self._get_bytes = get_bytes

    def fetch(self, task: FetchTask) -> Batch:
        years = range(task.start_date.year, task.end_date.year + 1)
        all_points: list[Point] = []
        last_hash = ""
        for year in years:
            raw = self._get_bytes(TREASURY_CSV_URL.format(year=year), timeout=20.0)
            last_hash = sha256_bytes(raw)
            batch = parse_treasury_csv(
                raw.decode("utf-8", "replace"),
                curve_id=self.curve_id,
                start=task.start_date,
                end=task.end_date,
                payload_sha256=last_hash,
            )
            all_points.extend(batch.points)
        return Batch(source=self.name, points=tuple(all_points), payload_sha256=last_hash)
