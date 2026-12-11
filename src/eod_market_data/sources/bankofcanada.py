"""Official Bank of Canada Valet API source (26 daily FX pairs & CAD sovereign bond yields; stdlib only)."""

from __future__ import annotations

import json
import math
import re
from datetime import date
from urllib.parse import urlencode

from ..models import Bar, Batch, Point, ProviderSchemaError, ValidationError
from .base import FetchTask, http_get_bytes, sha256_bytes

_FX_KEY_RE = re.compile(r"^FX([A-Z]{3})CAD$")
_BOC_TENOR_MAP: dict[str, str] = {
    "BD.CDN.2YR.DQ.YLD": "2Y",
    "BD.CDN.3YR.DQ.YLD": "3Y",
    "BD.CDN.5YR.DQ.YLD": "5Y",
    "BD.CDN.7YR.DQ.YLD": "7Y",
    "BD.CDN.10YR.DQ.YLD": "10Y",
    "BD.CDN.LONG.DQ.YLD": "LONG",
    "BD.CDN.RRB.DQ.YLD": "RRB",
}


_BOC_WILDCARD_TARGETS = frozenset({"", "*", "ALL", "*/CAD", "ALL/CAD"})


def _parse_cad_base(symbol: str) -> str | None:
    s = symbol.strip().upper().replace("=X", "")
    if s in _BOC_WILDCARD_TARGETS:
        return None
    if "/" in s:
        base, quote = s.split("/", 1)
    elif len(s) == 6:
        base, quote = s[:3], s[3:]
    elif len(s) == 3:
        base, quote = s, "CAD"
    else:
        raise ValidationError(f"Unsupported Bank of Canada FX symbol: {symbol!r}")
    if quote != "CAD" or len(base) != 3 or not base.isalpha() or base == "CAD":
        raise ValidationError(f"Bank of Canada FX requires XXX/CAD quote currency, got {symbol!r}")
    return base


def parse_boc_fx(
    payload: dict,
    *,
    start: date | None = None,
    end: date | None = None,
    currencies: set[str] | None = None,
    payload_sha256: str = "",
) -> Batch:
    """Parse Bank of Canada Valet `FX_RATES_DAILY` JSON into `eod_points` (`field='fx_rate'`)."""
    obs_list = payload.get("observations") if isinstance(payload, dict) else None
    if not isinstance(obs_list, list):
        raise ProviderSchemaError("Bank of Canada FX payload missing observations list")
    points: list[Point] = []
    for row in obs_list:
        if not isinstance(row, dict) or "d" not in row:
            continue
        try:
            d = date.fromisoformat(str(row["d"])[:10])
        except ValueError as exc:
            raise ProviderSchemaError(f"Invalid Bank of Canada date: {row.get('d')!r}") from exc
        if start and d < start:
            continue
        if end and d > end:
            continue
        for k, entry in row.items():
            m = _FX_KEY_RE.fullmatch(k)
            if not m or not isinstance(entry, dict):
                continue
            raw_v = entry.get("v")
            if raw_v is None or raw_v == "":
                continue
            base = m.group(1)
            if currencies and base not in currencies:
                continue
            try:
                val = float(raw_v)
            except (TypeError, ValueError) as exc:
                raise ProviderSchemaError(f"Invalid Bank of Canada FX value for {k}: {raw_v!r}") from exc
            if not math.isfinite(val) or val <= 0:
                raise ProviderSchemaError(f"Invalid Bank of Canada FX value for {k}: {raw_v!r}")
            points.append(
                Point(
                    series_id=f"{base}/CAD",
                    trade_date=d,
                    provider="boc",
                    field="fx_rate",
                    value=val,
                )
            )
    if not points:
        raise ProviderSchemaError("Bank of Canada FX returned no observations")
    return Batch(source="boc", points=tuple(points), payload_sha256=payload_sha256)


def parse_boc_yields(
    payload: dict,
    *,
    curve_id: str = "BOC_PAR",
    start: date | None = None,
    end: date | None = None,
    payload_sha256: str = "",
) -> Batch:
    """Parse Bank of Canada Valet `bond_yields_all` JSON into `eod_points` (`field='yield_pct'`, decimal)."""
    obs_list = payload.get("observations") if isinstance(payload, dict) else None
    if not isinstance(obs_list, list):
        raise ProviderSchemaError("Bank of Canada yield payload missing observations list")
    points: list[Point] = []
    for row in obs_list:
        if not isinstance(row, dict) or "d" not in row:
            continue
        try:
            d = date.fromisoformat(str(row["d"])[:10])
        except ValueError as exc:
            raise ProviderSchemaError(f"Invalid Bank of Canada date: {row.get('d')!r}") from exc
        if start and d < start:
            continue
        if end and d > end:
            continue
        for key, tenor in _BOC_TENOR_MAP.items():
            entry = row.get(key)
            if not isinstance(entry, dict):
                continue
            raw_v = entry.get("v")
            if raw_v is None or raw_v == "":
                continue
            try:
                val = float(raw_v)
            except (TypeError, ValueError) as exc:
                raise ProviderSchemaError(f"Invalid Bank of Canada yield for {key}: {raw_v!r}") from exc
            if not math.isfinite(val):
                raise ProviderSchemaError(f"Non-finite Bank of Canada yield for {key}: {raw_v!r}")
            points.append(
                Point(
                    series_id=f"{curve_id}:{tenor}",
                    trade_date=d,
                    provider="boc",
                    field="yield_pct",
                    value=val / 100.0,
                )
            )
    if not points:
        raise ProviderSchemaError("Bank of Canada yields returned no observations")
    return Batch(source="boc", points=tuple(points), payload_sha256=payload_sha256)


_BOC_BCPI_MAP: dict[str, str] = {
    "W.BCPI": "BCPI:TOTAL",
    "W.BCNE": "BCPI:EX_ENERGY",
    "W.ENER": "BCPI:ENERGY",
    "W.MTLS": "BCPI:METALS",
    "W.FOPR": "BCPI:FORESTRY",
    "W.AGRI": "BCPI:AGRICULTURE",
    "W.FISH": "BCPI:FISHERIES",
}


def parse_boc_bcpi(
    payload: dict,
    *,
    start: date | None = None,
    end: date | None = None,
    payload_sha256: str = "",
) -> Batch:
    """Parse Bank of Canada Valet `BCPI_WEEKLY` JSON into `eod_bars` (`basis='unadjusted'`)."""
    obs_list = payload.get("observations") if isinstance(payload, dict) else None
    if not isinstance(obs_list, list):
        raise ProviderSchemaError("Bank of Canada BCPI payload missing observations list")
    bars: list[Bar] = []
    for row in obs_list:
        if not isinstance(row, dict) or "d" not in row:
            continue
        try:
            d = date.fromisoformat(str(row["d"])[:10])
        except ValueError as exc:
            raise ProviderSchemaError(f"Invalid Bank of Canada date: {row.get('d')!r}") from exc
        if start and d < start:
            continue
        if end and d > end:
            continue
        for key, series_id in _BOC_BCPI_MAP.items():
            entry = row.get(key)
            if not isinstance(entry, dict):
                continue
            raw_v = entry.get("v")
            if raw_v is None or raw_v == "":
                continue
            val = float(raw_v)
            if math.isfinite(val) and val > 0:
                bars.append(
                    Bar(
                        instrument_id=series_id,
                        trade_date=d,
                        provider="boc",
                        close=val,
                        volume=None,
                        basis="unadjusted",
                    )
                )
    if not bars:
        raise ProviderSchemaError("Bank of Canada BCPI returned no observations")
    return Batch(source="boc", bars=tuple(bars), payload_sha256=payload_sha256)


class BankOfCanadaSource:
    """Official Bank of Canada Valet PullSource (`fx`, `yields`, or `bcpi` commodity indices)."""

    name = "boc"
    basis = "unadjusted"
    granularity = "symbol_batch"

    def __init__(self, *, mode: str = "fx", curve_id: str = "BOC_PAR", get_bytes=http_get_bytes) -> None:
        if mode not in {"fx", "yields", "bcpi"}:
            raise ValidationError(f"Unsupported BankOfCanadaSource mode: {mode!r}")
        self.mode = mode
        self.curve_id = curve_id
        self._get_bytes = get_bytes

    def fetch(self, task: FetchTask) -> Batch:
        groups = {"fx": "FX_RATES_DAILY", "yields": "bond_yields_all", "bcpi": "BCPI_WEEKLY"}
        group = groups[self.mode]
        ccys: set[str] | None = None
        if self.mode == "fx" and task.targets:
            parsed_ccys: set[str] = set()
            is_bulk = False
            for t in task.targets:
                base = _parse_cad_base(t.symbol)
                if base is None:
                    is_bulk = True
                    break
                parsed_ccys.add(base)
            if not is_bulk and parsed_ccys:
                ccys = parsed_ccys
        query = urlencode({"start_date": task.start_date.isoformat(), "end_date": task.end_date.isoformat()})
        url = f"https://www.bankofcanada.ca/valet/observations/group/{group}/json?{query}"
        raw = self._get_bytes(url, headers={"Accept": "application/json"}, timeout=20.0)
        h = sha256_bytes(raw)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProviderSchemaError(f"Invalid Bank of Canada JSON: {exc}") from exc
        if self.mode == "fx":
            return parse_boc_fx(
                payload, start=task.start_date, end=task.end_date, currencies=ccys or None, payload_sha256=h
            )
        if self.mode == "bcpi":
            return parse_boc_bcpi(payload, start=task.start_date, end=task.end_date, payload_sha256=h)
        return parse_boc_yields(
            payload, curve_id=self.curve_id, start=task.start_date, end=task.end_date, payload_sha256=h
        )
