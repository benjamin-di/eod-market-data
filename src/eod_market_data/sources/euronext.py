"""Official Euronext historical CSV source (XPAR, XAMS, XBRU, XLIS, XMIL, XDUB, XOSL; stdlib only)."""

from __future__ import annotations

import csv
import io
import math
import re
from datetime import UTC, date, datetime, timedelta
from urllib.parse import urlencode

from ..calendars import SessionCalendar, WeekdaySessionCalendar
from ..models import Bar, Batch, ProviderSchemaError, ValidationError
from .base import FetchTask, http_get_bytes, sha256_bytes

EURONEXT_MICS = frozenset({"XPAR", "XAMS", "XBRU", "XLIS", "XMIL", "XDUB", "XOSL", "XATH"})
_ISIN_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{10}$")


def _parse_num(raw: str | None, *, allow_zero: bool = False) -> float:
    if raw is None:
        raise ProviderSchemaError("Missing numeric field in Euronext CSV")
    s = raw.strip().replace(",", "")
    if not s or s == "-":
        raise ProviderSchemaError(f"Empty numeric field in Euronext CSV: {raw!r}")
    try:
        val = float(s)
    except ValueError as exc:
        raise ProviderSchemaError(f"Invalid numeric field in Euronext CSV: {raw!r}") from exc
    if not math.isfinite(val) or (val < 0 if allow_zero else val <= 0):
        raise ProviderSchemaError(f"Out-of-range numeric field in Euronext CSV: {raw!r}")
    return val


def parse_euronext_csv(
    text: str,
    instrument_id: str,
    *,
    isin: str,
    mic: str,
    start: date,
    end: date,
    calendar: SessionCalendar | None = None,
    now: datetime | None = None,
    payload_sha256: str = "",
) -> Batch:
    """Parse Euronext semicolon-delimited historical CSV with strict ISIN, range, and cutoff checks."""
    clean = text.lstrip("\ufeff")
    lines = [ln for ln in clean.splitlines() if ln.strip()]
    if len(lines) < 4:
        raise ProviderSchemaError("Euronext CSV missing header lines")
    if lines[2].strip().strip('"') != isin:
        raise ProviderSchemaError(f"Euronext ISIN mismatch: expected {isin!r}, got {lines[2].strip()!r}")

    reader = csv.DictReader(io.StringIO("\n".join(lines[3:])), delimiter=";")
    required = {"Date", "High", "Low", "Close", "Number of Shares"}
    if not reader.fieldnames or not required.issubset(set(reader.fieldnames)):
        raise ProviderSchemaError(f"Euronext CSV columns changed: {reader.fieldnames!r}")

    cal = calendar or WeekdaySessionCalendar()
    now_utc = now or datetime.now(UTC)
    bars: list[Bar] = []

    for row in reader:
        raw_date = (row.get("Date") or "").strip()
        if not raw_date:
            continue
        try:
            d = datetime.strptime(raw_date, "%d/%m/%Y").date()
        except ValueError as exc:
            raise ProviderSchemaError(f"Invalid Euronext date: {raw_date!r}") from exc
        if not (start <= d <= end):
            continue
        if not cal.is_session(mic, d) or now_utc < cal.session_close_utc(mic, d) + timedelta(minutes=15):
            continue
        close = _parse_num(row.get("Close"))
        high = _parse_num(row.get("High"))
        low = _parse_num(row.get("Low"))
        open_raw = (row.get("Open") or "").strip()
        open_val = _parse_num(open_raw) if open_raw and open_raw != "-" else None
        vol = _parse_num(row.get("Number of Shares"), allow_zero=True)
        if vol != int(vol):
            raise ProviderSchemaError(f"Non-integer Euronext share volume: {vol}")
        if not (low <= close <= high):
            raise ProviderSchemaError(f"Euronext close {close} outside [{low}, {high}] on {d}")
        bars.append(
            Bar(
                instrument_id=instrument_id,
                trade_date=d,
                provider="euronext",
                open=open_val,
                high=high,
                low=low,
                close=close,
                volume=vol,
                basis="unadjusted",
            )
        )

    if not bars:
        raise ProviderSchemaError(f"Euronext CSV returned no completed sessions for {isin}-{mic} in {start}..{end}")
    bars.sort(key=lambda b: b.trade_date)
    return Batch(source="euronext", bars=tuple(bars), payload_sha256=payload_sha256)


class EuronextSource:
    """Official Euronext historical CSV PullSource (`ISIN-MIC`)."""

    name = "euronext"
    basis = "unadjusted"
    granularity = "symbol_range"

    def __init__(self, *, calendar: SessionCalendar | None = None, get_bytes=http_get_bytes) -> None:
        self.calendar = calendar or WeekdaySessionCalendar()
        self._get_bytes = get_bytes

    def fetch(self, task: FetchTask) -> Batch:
        bars: list[Bar] = []
        last_hash = ""
        for tgt in task.targets:
            isin = str(tgt.config.get("isin") or tgt.symbol.split("-")[0]).strip().upper()
            mic = (tgt.mic or (tgt.symbol.split("-")[1] if "-" in tgt.symbol else "")).strip().upper()
            if not _ISIN_RE.fullmatch(isin) or mic not in EURONEXT_MICS:
                raise ValidationError(f"Invalid Euronext ISIN/MIC: {isin!r} / {mic!r}")
            key = f"{isin}-{mic}"
            params = urlencode(
                {
                    "format": "csv",
                    "decimal_separator": ".",
                    "date_form": "d/m/Y",
                    "op": "",
                    "adjusted": "",
                    "base100": "",
                    "startdate": task.start_date.isoformat(),
                    "enddate": task.end_date.isoformat(),
                }
            )
            url = f"https://live.euronext.com/en/ajax/AwlHistoricalPrice/getFullDownloadAjax/{key}?{params}"
            raw = self._get_bytes(
                url,
                headers={
                    "User-Agent": "Mozilla/5.0",
                    "Accept": "text/csv,*/*",
                    "Referer": f"https://live.euronext.com/en/product/equities/{key}/quotes",
                },
                timeout=20.0,
            )
            last_hash = sha256_bytes(raw)
            batch = parse_euronext_csv(
                raw.decode("utf-8-sig", "replace"),
                tgt.instrument_id,
                isin=isin,
                mic=mic,
                start=task.start_date,
                end=task.end_date,
                calendar=self.calendar,
                payload_sha256=last_hash,
            )
            bars.extend(batch.bars)
        return Batch(source=self.name, bars=tuple(bars), payload_sha256=last_hash)
