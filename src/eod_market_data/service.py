"""Pure JSON-safe QueryService over ReadStore (stdlib only; ready for CLI, HTTP, and MCP)."""

from __future__ import annotations

import base64
import json
import math
import re
from collections.abc import Callable, Sequence
from datetime import date
from typing import Any

from .models import (
    POINT_FIELD_UNITS,
    InstrumentNotFoundError,
    InvalidRangeError,
    MarketDataError,
    ValidationError,
)
from .read import ReadStore

MAX_POINTS = 1000
_FX_PAIR_RE = re.compile(r"[A-Z]{3}/[A-Z]{3}")
DEFAULT_LIMIT = 500


def _encode_cursor(offset: int) -> str:
    return base64.urlsafe_b64encode(json.dumps({"o": offset}).encode("ascii")).decode("ascii")


def _decode_cursor(cursor: str | None) -> int:
    if not cursor:
        return 0
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")).decode("ascii"))
        offset = int(data["o"])
        if offset < 0:
            raise ValueError("negative offset")
        return offset
    except Exception as exc:
        raise ValidationError(f"Invalid pagination cursor: {cursor!r}") from exc


def _clean_num(val: float | None) -> float | None:
    if val is None:
        return None
    if not math.isfinite(val):
        raise ValidationError(f"Non-finite numeric value in response: {val!r}")
    return float(val)


def _clamp_limit(limit: int, *, maximum: int = MAX_POINTS) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise ValidationError(f"limit must be a positive integer, got {limit!r}")
    return min(limit, maximum)


def _parse_opt_date(raw: date | str | None, name: str) -> date | None:
    if raw is None:
        return None
    if isinstance(raw, date) and not hasattr(raw, "hour"):
        return raw
    if isinstance(raw, str):
        try:
            return date.fromisoformat(raw)
        except ValueError as exc:
            raise InvalidRangeError(f"{name} must be YYYY-MM-DD: {raw!r}") from exc
    raise InvalidRangeError(f"{name} must be a date or ISO date string")


def _page(
    items: Sequence[Any], *, limit: int, cursor: str | None, order: str = "asc"
) -> tuple[Sequence[Any], str | None]:
    """Slice an ascending sequence into one page, optionally newest first."""
    if order not in {"asc", "desc"}:
        raise ValidationError(f"order must be 'asc' or 'desc', got {order!r}")
    offset = _decode_cursor(cursor)
    rows = items if order == "asc" else items[::-1]
    return rows[offset : offset + limit], _encode_cursor(offset + limit) if offset + limit < len(rows) else None


class QueryService:
    """Bounded, JSON-safe read facade over `ReadStore` with closed typed error envelopes."""

    def __init__(self, store: ReadStore, *, max_points: int = MAX_POINTS) -> None:
        self.store = store
        self.max_points = max_points

    def inspect(self) -> dict[str, Any]:
        return self.store.summary()

    def list_instruments(
        self,
        *,
        kind: str | None = None,
        limit: int = 100,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        lim = _clamp_limit(limit, maximum=self.max_points)
        offset = _decode_cursor(cursor)
        items = self.store.list_instruments(kind=kind)
        page = items[offset : offset + lim]
        next_cursor = _encode_cursor(offset + lim) if offset + lim < len(items) else None
        return {
            "total": len(items),
            "instruments": [
                {
                    "instrument_id": i.instrument_id,
                    "kind": i.kind,
                    "price_unit": i.price_unit,
                    "currency": i.currency,
                    "mic": i.mic,
                    "name": i.name,
                }
                for i in page
            ],
            "next_cursor": next_cursor,
        }

    def get_series(
        self,
        instrument_id: str,
        *,
        start: date | str | None = None,
        end: date | str | None = None,
        providers: Sequence[str] | None = None,
        adjustment: str = "split",
        limit: int = DEFAULT_LIMIT,
        cursor: str | None = None,
        order: str = "asc",
    ) -> dict[str, Any]:
        lim = _clamp_limit(limit, maximum=self.max_points)
        s = _parse_opt_date(start, "start")
        e = _parse_opt_date(end, "end")
        inst = self.store.get_instrument(instrument_id)
        bars = self.store.series(instrument_id, start=s, end=e, providers=providers, adjustment=adjustment)
        page, next_cursor = _page(bars, limit=lim, cursor=cursor, order=order)
        return {
            "instrument_id": inst.instrument_id,
            "currency": inst.currency,
            "price_unit": inst.price_unit,
            "adjustment": adjustment,
            "freshness": bars[-1].trade_date.isoformat() if bars else None,
            "total": len(bars),
            "bars": [
                {
                    "date": b.trade_date.isoformat(),
                    "provider": b.provider,
                    "basis": b.basis,
                    "open": _clean_num(b.open),
                    "high": _clean_num(b.high),
                    "low": _clean_num(b.low),
                    "close": _clean_num(b.close),
                    "volume": _clean_num(b.volume),
                    "is_final": b.is_final,
                }
                for b in page
            ],
            "next_cursor": next_cursor,
        }

    def get_latest(
        self,
        instrument_id: str,
        *,
        providers: Sequence[str] | None = None,
        on: date | str | None = None,
        adjustment: str = "split",
    ) -> dict[str, Any]:
        inst = self.store.get_instrument(instrument_id)
        bar = self.store.latest(
            instrument_id,
            providers=providers,
            on=_parse_opt_date(on, "on"),
            adjustment=adjustment,
        )
        return {
            "instrument_id": inst.instrument_id,
            "currency": inst.currency,
            "price_unit": inst.price_unit,
            "adjustment": adjustment,
            "freshness": bar.trade_date.isoformat() if bar else None,
            "bar": (
                {
                    "date": bar.trade_date.isoformat(),
                    "provider": bar.provider,
                    "basis": bar.basis,
                    "open": _clean_num(bar.open),
                    "high": _clean_num(bar.high),
                    "low": _clean_num(bar.low),
                    "close": _clean_num(bar.close),
                    "volume": _clean_num(bar.volume),
                    "is_final": bar.is_final,
                }
                if bar
                else None
            ),
        }

    def get_latest_batch(
        self,
        instrument_ids: Sequence[str],
        *,
        providers: Sequence[str] | None = None,
        adjustment: str = "split",
    ) -> dict[str, Any]:
        """Fetch latest resolved EOD bars for up to `max_points` instruments in one query."""
        ids = [str(i).strip() for i in instrument_ids if str(i).strip()]
        if len(ids) > self.max_points:
            raise ValidationError(f"Too many instrument_ids ({len(ids)} > {self.max_points})")
        found, missing = self.store.latest_batch(ids, providers=providers, adjustment=adjustment)
        items: dict[str, dict[str, Any]] = {}
        for iid, (inst, bar) in found.items():
            items[iid] = {
                "instrument_id": inst.instrument_id,
                "currency": inst.currency,
                "price_unit": inst.price_unit,
                "adjustment": adjustment,
                "freshness": bar.trade_date.isoformat() if bar else None,
                "bar": (
                    {
                        "date": bar.trade_date.isoformat(),
                        "provider": bar.provider,
                        "basis": bar.basis,
                        "open": _clean_num(bar.open),
                        "high": _clean_num(bar.high),
                        "low": _clean_num(bar.low),
                        "close": _clean_num(bar.close),
                        "volume": _clean_num(bar.volume),
                        "is_final": bar.is_final,
                    }
                    if bar
                    else None
                ),
            }
        return {"items": items, "missing": missing}

    def get_points(
        self,
        series_id: str,
        field: str,
        *,
        start: date | str | None = None,
        end: date | str | None = None,
        providers: Sequence[str] | None = None,
        limit: int = DEFAULT_LIMIT,
        cursor: str | None = None,
        order: str = "asc",
    ) -> dict[str, Any]:
        lim = _clamp_limit(limit, maximum=self.max_points)
        s = _parse_opt_date(start, "start")
        e = _parse_opt_date(end, "end")
        if field == "fx_rate" and _FX_PAIR_RE.fullmatch(series_id.strip().upper()):
            # Any pair resolves the way get_fx_rate does, not only the pairs a provider publishes directly.
            base, quote = series_id.strip().upper().split("/")
            pts = self.store.fx_series(base, quote, s, e, providers)
        else:
            pts = self.store.points(series_id, field, start=s, end=e, providers=providers)
        page, next_cursor = _page(pts, limit=lim, cursor=cursor, order=order)
        return {
            "series_id": series_id,
            "field": field,
            "unit": POINT_FIELD_UNITS.get(field),
            "freshness": pts[-1].trade_date.isoformat() if pts else None,
            "total": len(pts),
            "points": [
                {
                    "date": p.trade_date.isoformat(),
                    "provider": p.provider,
                    "value": _clean_num(p.value),
                    "is_final": p.is_final,
                }
                for p in page
            ],
            "next_cursor": next_cursor,
        }

    def get_fx_rate(
        self,
        base_ccy: str,
        quote_ccy: str,
        on: date | str,
        *,
        providers: Sequence[str] | None = None,
        max_staleness_days: int = 7,
    ) -> dict[str, Any]:
        d = _parse_opt_date(on, "on")
        if d is None:
            raise InvalidRangeError("on date is required")
        found = self.store.fx_rate(base_ccy, quote_ccy, d, providers=providers, max_staleness_days=max_staleness_days)
        if found is None:
            return {
                "base_ccy": base_ccy.upper(),
                "quote_ccy": quote_ccy.upper(),
                "requested_date": d.isoformat(),
                "rate": None,
                "obs_date": None,
                "provider": None,
            }
        rate, obs_date, prov = found
        return {
            "base_ccy": base_ccy.upper(),
            "quote_ccy": quote_ccy.upper(),
            "requested_date": d.isoformat(),
            "rate": _clean_num(rate),
            "obs_date": obs_date.isoformat(),
            "provider": prov,
        }

    def get_fx_rates(
        self,
        pairs: Sequence[str],
        on: date | str,
        *,
        providers: Sequence[str] | None = None,
        max_staleness_days: int = 7,
    ) -> dict[str, Any]:
        """Resolve multiple FX pairs (e.g. `['EUR/USD', 'USD/CAD']`) in one database round-trip."""
        d = _parse_opt_date(on, "on")
        if d is None:
            raise InvalidRangeError("on date is required")
        if len(pairs) > self.max_points:
            raise ValidationError(f"Too many FX pairs ({len(pairs)} > {self.max_points})")
        parsed: list[tuple[str, str]] = []
        for raw in pairs:
            s = str(raw).strip().upper()
            if "/" not in s:
                raise ValidationError(f"FX pair must be 'BASE/QUOTE', got {raw!r}")
            b, q = s.split("/", 1)
            if len(b) != 3 or len(q) != 3 or not b.isalpha() or not q.isalpha():
                raise ValidationError(f"Invalid FX pair: {raw!r}")
            parsed.append((b, q))
        resolved = self.store.fx_rates_batch(parsed, d, providers=providers, max_staleness_days=max_staleness_days)
        rates: dict[str, dict[str, Any]] = {}
        for (b, q), found in resolved.items():
            key = f"{b}/{q}"
            if found is None:
                rates[key] = {"rate": None, "obs_date": None, "provider": None}
            else:
                rate, obs_date, prov = found
                rates[key] = {"rate": _clean_num(rate), "obs_date": obs_date.isoformat(), "provider": prov}
        return {"requested_date": d.isoformat(), "rates": rates}

    def get_fx_series(
        self,
        base_ccy: str,
        quote_ccy: str,
        *,
        start: date | str | None = None,
        end: date | str | None = None,
        providers: Sequence[str] | None = None,
        max_staleness_days: int = 7,
        limit: int = DEFAULT_LIMIT,
        cursor: str | None = None,
        order: str = "asc",
    ) -> dict[str, Any]:
        """Resolve a dated daily FX series (direct, inverse, or single-hop pivot) with pagination."""
        lim = _clamp_limit(limit, maximum=self.max_points)
        s = _parse_opt_date(start, "start")
        e = _parse_opt_date(end, "end")
        pts = self.store.fx_series(
            base_ccy,
            quote_ccy,
            start=s,
            end=e,
            providers=providers,
            max_staleness_days=max_staleness_days,
        )
        page, next_cursor = _page(pts, limit=lim, cursor=cursor, order=order)
        return {
            "base_ccy": base_ccy.strip().upper(),
            "quote_ccy": quote_ccy.strip().upper(),
            "freshness": pts[-1].trade_date.isoformat() if pts else None,
            "total": len(pts),
            "points": [
                {
                    "date": p.trade_date.isoformat(),
                    "provider": p.provider,
                    "value": _clean_num(p.value),
                    "is_final": p.is_final,
                }
                for p in page
            ],
            "next_cursor": next_cursor,
        }

    def get_yield_curve(
        self,
        curve_id: str,
        on: date | str,
        *,
        providers: Sequence[str] | None = None,
        max_staleness_days: int = 7,
    ) -> dict[str, Any]:
        d = _parse_opt_date(on, "on")
        if d is None:
            raise InvalidRangeError("on date is required")
        curve, cdate = self.store.yield_curve(curve_id, d, providers=providers, max_staleness_days=max_staleness_days)
        return {
            "curve_id": curve_id,
            "requested_date": d.isoformat(),
            "curve_date": cdate.isoformat() if cdate else None,
            "unit": POINT_FIELD_UNITS["yield_pct"],
            "tenors": {k: _clean_num(v) for k, v in curve.items()},
        }

    def get_coverage(self, instrument_id: str, *, provider: str | None = None) -> dict[str, Any]:
        return self.store.coverage(instrument_id, provider=provider)

    def _lookup_id(
        self, item_id: str, as_of: date, until: date | None, providers: Sequence[str] | None
    ) -> dict[str, Any] | None:
        """Latest observation of one stored instrument or series: `ok`, `empty`, or None when the id is unknown."""
        ids: dict[str, Any] = {}
        series_id = item_id
        try:
            inst = self.store.get_instrument(item_id)
        except InstrumentNotFoundError:
            pass
        else:
            bar = self.get_latest(item_id, providers=providers, on=until)
            if bar["bar"] is not None:
                return {"status": "ok", "type": "bar", **bar}
            ids = {"instrument_id": inst.instrument_id, "currency": inst.currency}
            series_id = item_id.removeprefix("FX:")
        point = self._latest_point(series_id, as_of, until, providers)
        if point is not None:
            return {"status": "ok", "type": "point", **ids, **point}
        if ids or self.store.latest_observation([series_id]) is not None:
            return {
                "status": "empty",
                **(ids or {"series_id": series_id}),
                "message": "Tracked, but no observations match the requested date and providers",
            }
        return None

    def _latest_point(
        self, series_id: str, as_of: date, until: date | None, providers: Sequence[str] | None
    ) -> dict[str, Any] | None:
        """Newest stored point of `series_id` up to `until`; currency pairs use the FX resolver."""
        from .models import POINT_FIELDS

        if _FX_PAIR_RE.fullmatch(series_id.upper()):
            base, quote = series_id.upper().split("/")
            found = self.store.fx_rate(base, quote, as_of, providers=providers)
            if found is not None:
                rate, obs_date, prov = found
                return self._point_payload(series_id, "fx_rate", obs_date, rate, prov)
        for fld in sorted(POINT_FIELDS):
            pts = self.store.points(series_id, fld, end=until, providers=providers)
            if pts:
                return self._point_payload(series_id, fld, pts[-1].trade_date, pts[-1].value, pts[-1].provider)
        return None

    @staticmethod
    def _point_payload(series_id: str, fld: str, on: date, value: float, provider: str) -> dict[str, Any]:
        return {
            "series_id": series_id,
            "field": fld,
            "date": on.isoformat(),
            "value": _clean_num(value),
            "unit": POINT_FIELD_UNITS[fld],
            "provider": provider,
        }

    def search(self, query: str, *, kind: str | None = None, limit: int = 20) -> dict[str, Any]:
        """Search locally stored instruments, identifiers, and point series by name, ticker, ISIN, or alias."""
        lim = _clamp_limit(limit, maximum=self.max_points)
        matches = self.store.search(query, kind=kind, limit=lim)
        return {"query": query, "total": len(matches), "matches": matches}

    def get(
        self,
        query: str,
        *,
        on: date | str | None = None,
        providers: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Unified read-only lookup across bars, points, FX pairs, and yield curves by ID, ticker, ISIN, or name."""
        from .symbology import resolve_alias

        q = query.strip()
        if not q:
            raise ValidationError("query must be non-empty")
        until = _parse_opt_date(on, "on")
        as_of = until or date.today()

        # 1. Direct FX pair (e.g. "EUR/USD")
        if _FX_PAIR_RE.fullmatch(q.upper()):
            fx = self.get_fx_rate(q[:3], q[4:], as_of, providers=providers)
            if fx["rate"] is not None:
                return {"status": "ok", "type": "fx", **fx}

        # 2. Exact instrument or series id
        hit = self._lookup_id(q, as_of, until, providers)
        if hit is not None:
            return hit

        # 3. Yield curve prefix (e.g. "UST_PAR", "SWAP_USD", "BOE_OIS", "JGB")
        if ":" not in q and q.replace("_", "").isalnum():
            yc = self.get_yield_curve(q.upper(), as_of, providers=providers)
            if yc["tenors"]:
                return {"status": "ok", "type": "yield_curve", **yc}

        # 4. Plain-English macro names ("US 10Y", "eur swap 10y", "brent") that a stored series answers
        alias_id = resolve_alias(q)
        if alias_id is not None:
            hit = self._lookup_id(alias_id, as_of, until, providers)
            if hit is not None:
                return hit

        # 5. Tokenized local search fallback
        matches = self.store.search(q, limit=10)
        if not matches:
            return {
                "status": "not_tracked",
                "query": q,
                "hint": "No stored series or matching official listing. Try the exact ticker or ISIN.",
            }
        if len(matches) == 1:
            hit = self._lookup_id(matches[0]["id"], as_of, until, providers)
            if hit is not None:
                return hit
        return {"status": "ambiguous", "query": q, "candidates": matches}


def execute_safe(fn: Callable[..., dict[str, Any]], *args: Any, **kwargs: Any) -> dict[str, Any]:
    """Run a QueryService method inside a closed JSON error envelope."""
    try:
        return {"ok": True, "data": fn(*args, **kwargs)}
    except MarketDataError as exc:
        return {"ok": False, "error": {"code": exc.code, "message": str(exc)}}
    except Exception as exc:
        return {"ok": False, "error": {"code": "internal_error", "message": f"Unexpected {type(exc).__name__}"}}
