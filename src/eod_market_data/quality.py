"""Data-quality and cross-provider reconciliation checks over ReadStore (stdlib only)."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from itertools import pairwise
from typing import Any

from .calendars import WeekdaySessionCalendar
from .models import POINT_FIELDS, BasisMismatchError
from .read import ReadStore
from .sources.registry import source_info


def _staleness_finding(
    instrument_id: str,
    latest_date: date,
    providers: Iterable[str],
    *,
    mic: str | None,
    calendar: Any | None,
    today: date,
) -> dict[str, Any] | None:
    infos = [source_info(p) for p in sorted(set(providers))]
    best_info = min(infos, key=lambda info: info.max_sessions_behind) if infos else source_info("")
    effective_mic = mic or best_info.calendar_mic
    fallback_cal = WeekdaySessionCalendar()
    cal = calendar if calendar is not None else fallback_cal
    expected = cal.expected_session(effective_mic, today)
    if latest_date >= expected:
        return None
    oldest = today - timedelta(days=400)
    missing_from = max(latest_date, oldest) + timedelta(days=1)
    if missing_from <= expected:
        sessions_fn = cal.sessions_in_range if hasattr(cal, "sessions_in_range") else fallback_cal.sessions_in_range
        behind = len(sessions_fn(effective_mic, missing_from, expected))
    else:
        behind = 0
    if behind <= best_info.max_sessions_behind:
        return None
    return {
        "kind": "stale_series",
        "severity": "warn",
        "instrument_id": instrument_id,
        "latest_date": latest_date.isoformat(),
        "expected_date": expected.isoformat(),
        "mic": mic,
    }


def check_points(
    store: ReadStore,
    *,
    since: date | None = None,
    fx_divergence_threshold: float = 0.03,
    yield_jump_threshold: float = 0.01,
) -> list[dict[str, Any]]:
    """Cross-check FX between providers on equal dates and flag implausible daily yield moves.

    The FX threshold allows for the hours between official fixings; `yield_jump_threshold` is a
    decimal fraction, so 0.01 is one percentage point.
    """
    findings: list[dict[str, Any]] = []
    policy = store.source_policy("fx_rate")
    book = store.fx_book(start=since)
    providers = [p for p in policy if p in book.providers] + [p for p in book.providers if p not in policy]
    currencies = sorted({ccy for sid in book.series_ids() for ccy in sid.split("/")} - {"USD"})
    for ccy in currencies:
        by_date: dict[date, list[tuple[str, float]]] = {}
        for prov in providers:
            for d, rate in book.same_day_rates("USD", ccy, prov):
                by_date.setdefault(d, []).append((prov, rate))
        for d, quotes in sorted(by_date.items()):
            ref_prov, ref = quotes[0]
            for prov, rate in quotes[1:]:
                diff = abs(rate / ref - 1.0)
                if diff > fx_divergence_threshold:
                    findings.append(
                        {
                            "kind": "fx_provider_divergence",
                            "severity": "warn",
                            "series_id": f"USD/{ccy}",
                            "date": d.isoformat(),
                            "providers": [ref_prov, prov],
                            "values": [ref, rate],
                            "diff_pct": round(diff, 6),
                        }
                    )
    for sid in store.point_series_ids("yield_pct"):
        for prev, curr in pairwise(store.points(sid, "yield_pct", start=since)):
            move = abs(curr.value - prev.value)
            if move > yield_jump_threshold:
                findings.append(
                    {
                        "kind": "large_yield_jump",
                        "severity": "warn",
                        "series_id": sid,
                        "provider": curr.provider,
                        "prev_date": prev.trade_date.isoformat(),
                        "date": curr.trade_date.isoformat(),
                        "values": [prev.value, curr.value],
                    }
                )
    return findings


def check_db(
    store: ReadStore,
    *,
    calendar: Any | None = None,
    as_of: date | None = None,
    jump_threshold: float = 0.25,
    divergence_threshold: float = 0.01,
    base_currency: str | None = None,
) -> dict[str, Any]:
    """Audit stored market data for cross-provider divergence, jumps, staleness, and FX gaps."""
    today = as_of or datetime.now(UTC).date()
    findings: list[dict[str, Any]] = []
    instruments = store.list_instruments()

    for inst in instruments:
        raw = store.raw_bars(inst.instrument_id)
        if not raw:
            # Point-based series (bonds pct_of_par, rates, FX) live in eod_points rather than eod_bars.
            candidates = (
                (inst.instrument_id, inst.instrument_id[3:])
                if inst.instrument_id.startswith("FX:")
                else (inst.instrument_id,)
            )
            pts = [p for sid in candidates for fld in POINT_FIELDS for p in store.points(sid, fld)]
            if pts:
                latest_pt = max(p.trade_date for p in pts)
                stale = _staleness_finding(
                    inst.instrument_id,
                    latest_pt,
                    (p.provider for p in pts),
                    mic=inst.mic,
                    calendar=calendar,
                    today=today,
                )
                if stale is not None:
                    findings.append(stale)
                continue
            findings.append(
                {
                    "kind": "empty_instrument",
                    "severity": "warn",
                    "instrument_id": inst.instrument_id,
                    "detail": "No EOD bars stored",
                }
            )
            continue

        # 1. Cross-provider close reconciliation on overlapping dates (same basis)
        by_date: dict[date, list[Any]] = {}
        for b in raw:
            by_date.setdefault(b.trade_date, []).append(b)
        for d, bars in sorted(by_date.items()):
            if len(bars) < 2:
                continue
            by_basis: dict[str, list[Any]] = {}
            for b in bars:
                by_basis.setdefault(b.basis, []).append(b)
            for basis, group in by_basis.items():
                if len(group) < 2:
                    continue
                ref = group[0]
                for other in group[1:]:
                    diff_pct = abs(other.close - ref.close) / ref.close
                    if diff_pct > divergence_threshold:
                        findings.append(
                            {
                                "kind": "provider_divergence",
                                "severity": "error",
                                "instrument_id": inst.instrument_id,
                                "date": d.isoformat(),
                                "basis": basis,
                                "providers": [ref.provider, other.provider],
                                "closes": [ref.close, other.close],
                                "diff_pct": round(diff_pct, 6),
                            }
                        )

        # 2. Staleness check against venue calendar (honoring provider publication lag)
        latest_date = max(b.trade_date for b in raw)
        stale = _staleness_finding(
            inst.instrument_id,
            latest_date,
            (b.provider for b in raw),
            mic=inst.mic,
            calendar=calendar,
            today=today,
        )
        if stale is not None:
            findings.append(stale)

        # 3. Single-day jump guard per provider (avoids false basis-mixing errors)
        providers = sorted({b.provider for b in raw})
        for prov in providers:
            try:
                series = store.series(inst.instrument_id, providers=[prov], adjustment="split")
            except BasisMismatchError:
                continue
            for prev, curr in pairwise(series):
                move = abs(curr.close - prev.close) / prev.close
                if move > jump_threshold:
                    findings.append(
                        {
                            "kind": "large_price_jump",
                            "severity": "warn",
                            "instrument_id": inst.instrument_id,
                            "provider": prov,
                            "prev_date": prev.trade_date.isoformat(),
                            "date": curr.trade_date.isoformat(),
                            "prev_close": prev.close,
                            "close": curr.close,
                            "move_pct": round(move, 6),
                        }
                    )

        # 4. Optional FX coverage check for non-base currencies
        if base_currency and inst.currency and inst.currency != base_currency.upper():
            fx = store.fx_rate(base_currency.upper(), inst.currency, latest_date)
            if fx is None:
                findings.append(
                    {
                        "kind": "missing_fx",
                        "severity": "warn",
                        "instrument_id": inst.instrument_id,
                        "currency": inst.currency,
                        "base_currency": base_currency.upper(),
                        "date": latest_date.isoformat(),
                    }
                )

    # Point series change daily and old findings cannot be acted on, so only the last quarter is checked.
    findings.extend(check_points(store, since=today - timedelta(days=90)))

    errors = sum(1 for f in findings if f["severity"] == "error")
    warnings = sum(1 for f in findings if f["severity"] == "warn")
    return {
        "ok": errors == 0,
        "as_of": today.isoformat(),
        "instruments_checked": len(instruments),
        "errors": errors,
        "warnings": warnings,
        "findings": findings,
    }
