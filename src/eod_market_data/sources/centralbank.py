"""Official ECB / central-bank FX & rates source backed by optional `centralbank-data`."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date
from typing import Any

from ..models import Batch, Point, ProviderUnavailableError, ValidationError
from .base import FetchTask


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
                "centralbank-data is not installed; install `centralbank-data>=0.3.0` to use CentralBankFxSource"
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
