"""Official ECB / central-bank FX & rates source backed by optional `centralbank-data`."""

from __future__ import annotations

import csv
import io
from collections.abc import Iterable
from datetime import date, datetime
from typing import Any

from ..models import Batch, Point, ProviderNoDataError, ProviderSchemaError, ProviderUnavailableError, ValidationError
from .base import FetchTask, RowAudit, http_get_bytes, sha256_bytes

ECB_EXR_URL = (
    "https://data-api.ecb.europa.eu/service/data/EXR/D..EUR.SP00.A?startPeriod={start}&endPeriod={end}&format=csvdata"
)
_WILDCARD_TARGETS = frozenset({"", "*", "ALL", "EUR/*", "EUR/ALL"})


def _parse_ecb_target_ccy(symbol: str) -> str | None:
    sym = symbol.strip().upper().replace("=X", "")
    if sym in _WILDCARD_TARGETS:
        return None
    if "/" in sym:
        base, quote = sym.split("/", 1)
    elif len(sym) == 6 and sym.startswith("EUR"):
        base, quote = sym[:3], sym[3:]
    elif len(sym) == 3 and sym.isalpha():
        base, quote = "EUR", sym
    else:
        raise ValidationError(f"Unsupported ECB FX symbol: {symbol!r}")
    if base != "EUR" or len(quote) != 3 or not quote.isalpha() or quote == "EUR":
        raise ValidationError(f"ECB EXR series requires EUR/XXX pair, got {symbol!r}")
    return quote


def parse_ecb_exr_csv(
    text: str,
    *,
    currencies: set[str] | None = None,
    start: date | None = None,
    end: date | None = None,
    payload_sha256: str = "",
) -> Batch:
    """Parse ECB SDMX CSV (`EXR/D..EUR.SP00.A?format=csvdata`) into `EUR/{CCY}` `fx_rate` points."""
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    fieldnames = set(reader.fieldnames or ())
    if not {"CURRENCY", "TIME_PERIOD", "OBS_VALUE"} <= fieldnames:
        raise ProviderSchemaError("ECB EXR CSV missing required CURRENCY/TIME_PERIOD/OBS_VALUE columns")
    allowed = {c.strip().upper() for c in currencies} if currencies else None
    points: list[Point] = []
    audit = RowAudit()
    seen: set[tuple[str, date]] = set()
    seen_row = False
    for row in reader:
        seen_row = True
        ccy = (row.get("CURRENCY") or "").strip().upper()
        if len(ccy) != 3 or not ccy.isalpha() or ccy == "EUR":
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
        points.append(Point(series_id=f"EUR/{ccy}", trade_date=d, provider="ecb", field="fx_rate", value=val))
    if not points:
        raise audit.empty_error("ECB EXR CSV returned no observations in requested range", nothing_sent=not seen_row)
    return Batch(source="ecb", points=tuple(points), payload_sha256=payload_sha256)


class EcbExrSource:
    """Zero-dependency stdlib ECB daily FX reference rates (`EXR/D..EUR.SP00.A`, all ~30+ currencies)."""

    name = "ecb"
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
                parsed = _parse_ecb_target_ccy(tgt.symbol)
                if parsed is None:
                    is_bulk = True
                    break
                ccys.add(parsed)
            if not is_bulk and ccys:
                requested = ccys
        url = ECB_EXR_URL.format(start=task.start_date.isoformat(), end=task.end_date.isoformat())
        raw = self._get_bytes(url, headers={"Accept": "text/csv"}, timeout=60.0)
        if not raw.strip():  # the ECB answers an empty window with an empty 200
            raise ProviderNoDataError(
                f"ECB has not published {task.start_date.isoformat()}..{task.end_date.isoformat()} yet"
            )
        return parse_ecb_exr_csv(
            raw.decode("utf-8", "replace"),
            currencies=requested,
            start=task.start_date,
            end=task.end_date,
            payload_sha256=sha256_bytes(raw),
        )


def parse_ecb_fx_observations(
    observations: Iterable[tuple[date | str, float]],
    *,
    quote_ccy: str,
    base_ccy: str = "EUR",
    start: date | None = None,
    end: date | None = None,
    provider: str = "ecb",
) -> Batch:
    """Convert dated `(date, rate)` observations from centralbank-data into a `Batch` of `fx_rate` points."""
    base = base_ccy.strip().upper()
    quote = quote_ccy.strip().upper()
    if len(base) != 3 or len(quote) != 3 or base == quote:
        raise ValidationError(f"Invalid FX pair: {base}/{quote}")
    series_id = f"{base}/{quote}"
    points: list[Point] = []
    for raw_d, val in observations:
        d = date.fromisoformat(raw_d[:10]) if isinstance(raw_d, str) else raw_d
        if start and d < start:
            continue
        if end and d > end:
            continue
        points.append(Point(series_id=series_id, trade_date=d, provider=provider, field="fx_rate", value=float(val)))
    return Batch(source=provider, points=tuple(points))


class CentralBankFxSource:
    """Official 16:00 CET ECB FX reference rates via optional `centralbank-data` (`CentralBankService`)."""

    name = "ecb"
    basis = "unadjusted"
    granularity = "symbol_range"

    def __init__(self, *, service: Any | None = None) -> None:
        self._service = service

    def _get_service(self) -> Any:
        if self._service is not None:
            return self._service
        try:
            from centralbank_data import CentralBankService  # type: ignore[import-not-found]
        except ImportError as exc:
            raise ProviderUnavailableError(
                'centralbank-data is not installed; install with `pip install "eod-market-data[centralbank]"`'
            ) from exc
        self._service = CentralBankService()
        return self._service

    def fetch(self, task: FetchTask) -> Batch:
        svc = self._get_service()
        pts: list[Point] = []
        for tgt in task.targets:
            sym = tgt.symbol.strip().upper().replace("=X", "")
            if "/" in sym:
                base, quote = sym.split("/", 1)
            elif len(sym) == 6 and sym.startswith("EUR"):
                base, quote = sym[:3], sym[3:]
            elif len(sym) == 3:
                base, quote = "EUR", sym
            else:
                raise ValidationError(f"Unsupported ECB FX symbol: {tgt.symbol!r}")
            if base != "EUR":
                raise ValidationError(f"ECB EXR series requires EUR base currency, got {base!r}")

            series_key = f"ecb:EXR:D.{quote}.EUR.SP00.A"
            res = svc.get_series(series_key, start=task.start_date.isoformat(), end=task.end_date.isoformat())
            obs: list[tuple[date | str, float]] = []
            items = getattr(res, "observations", res)
            for item in items:
                if isinstance(item, dict):
                    d_val = item.get("date") or item.get("period")
                    v_val = item.get("value")
                else:
                    d_val = getattr(item, "date", None) or getattr(item, "period", None)
                    v_val = getattr(item, "value", None)
                if d_val is not None and v_val is not None:
                    obs.append((d_val, float(v_val)))
            batch = parse_ecb_fx_observations(
                obs,
                quote_ccy=quote,
                base_ccy="EUR",
                start=task.start_date,
                end=task.end_date,
                provider=self.name,
            )
            pts.extend(batch.points)
        return Batch(source=self.name, points=tuple(pts))


class CentralBankSeriesSource:
    """Generic centralbank-data PullSource for any ECB/BoE/Bundesbank/SNB/Riksbank/Norges/BIS FX or yield series."""

    name = "centralbank"
    basis = "unadjusted"
    granularity = "symbol_range"

    def __init__(self, *, service: Any | None = None) -> None:
        self._service = service

    def _get_service(self) -> Any:
        if self._service is not None:
            return self._service
        try:
            from centralbank_data import CentralBankService  # type: ignore[import-not-found]
        except ImportError as exc:
            raise ProviderUnavailableError(
                'centralbank-data is not installed; install with `pip install "eod-market-data[centralbank]"`'
            ) from exc
        self._service = CentralBankService()
        return self._service

    def fetch(self, task: FetchTask) -> Batch:
        svc = self._get_service()
        pts: list[Point] = []
        for tgt in task.targets:
            cb_series_id = tgt.symbol.strip()
            field = str(tgt.config.get("field") or "yield_pct")
            scale = float(tgt.config.get("scale", 0.01 if field == "yield_pct" else 1.0))
            provider_slug = cb_series_id.split(":", 1)[0].lower() if ":" in cb_series_id else self.name
            res = svc.get_series(cb_series_id, start=task.start_date.isoformat(), end=task.end_date.isoformat())
            items = getattr(res, "observations", res)
            for item in items:
                if isinstance(item, dict):
                    d_val = item.get("date") or item.get("period")
                    v_val = item.get("value")
                else:
                    d_val = getattr(item, "date", None) or getattr(item, "period", None)
                    v_val = getattr(item, "value", None)
                if d_val is None or v_val is None:
                    continue
                try:
                    if isinstance(d_val, datetime):
                        d = d_val.date()
                    elif isinstance(d_val, date):
                        d = d_val
                    else:
                        d = date.fromisoformat(str(d_val).strip()[:10])
                    num_val = float(v_val) * scale
                except (TypeError, ValueError) as exc:
                    raise ProviderSchemaError(
                        f"Invalid centralbank-data observation ({d_val!r}, {v_val!r}) for {cb_series_id}"
                    ) from exc
                if not (task.start_date <= d <= task.end_date):
                    continue
                pts.append(
                    Point(
                        series_id=tgt.instrument_id,
                        trade_date=d,
                        provider=provider_slug,
                        field=field,
                        value=num_val,
                    )
                )
        if not pts:
            raise ProviderSchemaError(
                f"centralbank-data returned no observations in {task.start_date}..{task.end_date}"
            )
        return Batch(source=self.name, points=tuple(pts))
