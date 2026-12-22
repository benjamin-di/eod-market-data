"""Official US Treasury daily par-yield curve CSV source (all tenors into eod_points, stdlib only)."""

from __future__ import annotations

import csv
import io
from datetime import date, datetime

from ..models import Batch, Point, ProviderNoDataError, ProviderSchemaError, ProviderUnavailableError
from .base import FetchTask, RowAudit, http_get_bytes, sha256_bytes

TREASURY_CSV_URLS: dict[str, str] = {
    "par": (
        "https://home.treasury.gov/resource-center/data-chart-center/"
        "interest-rates/daily-treasury-rate-archives/par-yield-curve-rates-{year}.csv"
    ),
    "real": (
        "https://home.treasury.gov/resource-center/data-chart-center/"
        "interest-rates/daily-treasury-rate-archives/par-real-yield-curve-rates-{year}.csv"
    ),
    "bills": (
        "https://home.treasury.gov/resource-center/data-chart-center/"
        "interest-rates/daily-treasury-rate-archives/bill-rates-{year}.csv"
    ),
}
TREASURY_CSV_URL = TREASURY_CSV_URLS["par"]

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
    # Real yield curve (TIPS) columns
    "5 YR": "5Y",
    "7 YR": "7Y",
    "10 YR": "10Y",
    "20 YR": "20Y",
    "30 YR": "30Y",
    # T-bill coupon-equivalent columns
    "4 WEEKS COUPON EQUIVALENT": "4W",
    "6 WEEKS COUPON EQUIVALENT": "6W",
    "8 WEEKS COUPON EQUIVALENT": "8W",
    "13 WEEKS COUPON EQUIVALENT": "13W",
    "17 WEEKS COUPON EQUIVALENT": "17W",
    "26 WEEKS COUPON EQUIVALENT": "26W",
    "52 WEEKS COUPON EQUIVALENT": "52W",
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
    if not set(TENOR_LABEL_MAP) & set(reader.fieldnames):
        raise ProviderSchemaError(f"US Treasury CSV has no known tenor column: {reader.fieldnames!r}")
    points: list[Point] = []
    audit = RowAudit()
    for row in reader:
        raw_date = (row.get("Date") or "").strip()
        if not raw_date:
            continue
        d = datetime.strptime(raw_date, "%m/%d/%Y").date()
        if (start and d < start) or (end and d > end):
            audit.understood += 1
            continue
        for col, tenor in TENOR_LABEL_MAP.items():
            if col not in row:
                continue
            val = audit.number(row[col])
            if val is None:
                continue
            points.append(
                Point(
                    series_id=f"{curve_id}:{tenor}",
                    trade_date=d,
                    provider="treasury",
                    field="yield_pct",
                    value=val / 100.0,
                )
            )
    if not points:
        raise audit.empty_error("US Treasury CSV returned no yield observations")
    return Batch(source="treasury", points=tuple(points), payload_sha256=payload_sha256)


class TreasurySource:
    """Official US Treasury daily yield curve PullSource (`par`, `real` TIPS, or `bills`)."""

    name = "treasury"
    basis = "unadjusted"
    granularity = "symbol_batch"

    def __init__(self, *, mode: str = "par", curve_id: str | None = None, get_bytes=http_get_bytes) -> None:
        if mode not in TREASURY_CSV_URLS:
            raise ValueError(f"Unsupported US Treasury mode: {mode!r} (choose from {sorted(TREASURY_CSV_URLS)})")
        self.mode = mode
        default_curves = {"par": "UST_PAR", "real": "UST_REAL", "bills": "UST_BILL"}
        self.curve_id = curve_id or default_curves[mode]
        self._get_bytes = get_bytes

    def fetch(self, task: FetchTask) -> Batch:
        years = range(task.start_date.year, task.end_date.year + 1)
        all_points: list[Point] = []
        last_hash = ""
        template = TREASURY_CSV_URLS[self.mode]
        for year in years:
            try:
                raw = self._get_bytes(template.format(year=year), timeout=20.0)
                last_hash = sha256_bytes(raw)
                batch = parse_treasury_csv(
                    raw.decode("utf-8", "replace"), curve_id=self.curve_id, start=task.start_date, end=task.end_date
                )
            except ProviderNoDataError:
                continue
            except ProviderUnavailableError as exc:
                # The file for a new year appears with its first business day, not on New Year's Day.
                if exc.status_code == 404 and (year, 1) == (task.end_date.year, task.end_date.month):
                    continue
                raise
            all_points.extend(batch.points)
        if not all_points:
            raise ProviderNoDataError(
                f"US Treasury has not published {self.curve_id} for "
                f"{task.start_date.isoformat()}..{task.end_date.isoformat()} yet"
            )
        return Batch(source=self.name, points=tuple(all_points), payload_sha256=last_hash)
