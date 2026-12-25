"""Granularity-aware SyncPlanner (`symbol_range`, `venue_date`, `symbol_batch`)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta

from ..calendars import SessionCalendar
from ..models import POINT_FIELDS, InstrumentNotFoundError
from ..read import ReadStore
from .base import FetchTarget, FetchTask, PullSource


def point_series_candidates(tgt: FetchTarget) -> tuple[str, ...]:
    candidates: list[str] = [tgt.instrument_id]
    if tgt.instrument_id.startswith("FX:"):
        candidates.append(tgt.instrument_id[3:])
    sym = tgt.symbol.strip().upper().replace("=X", "")
    if "/" in sym and len(sym) == 7:
        candidates.append(sym)
    elif len(sym) == 6 and sym.isalpha():
        candidates.append(f"{sym[:3]}/{sym[3:6]}")
    return tuple(dict.fromkeys(candidates))


def bar_provider_for(source_name: str) -> str:
    if source_name == "twelvedata_equity":
        return "twelvedata"
    return source_name


def point_provider_for(source_name: str, tgt: FetchTarget) -> str:
    if source_name == "boc_yields":
        return "boc"
    if source_name == "centralbank" and ":" in tgt.symbol:
        return tgt.symbol.split(":", 1)[0].strip().lower()
    return source_name


def completed_session_for(
    mic: str | None, calendar: SessionCalendar, now: datetime, *, fallback_mic: str = "XNYS"
) -> date:
    """Return the latest completed venue session as of aware UTC `now` (15m post-close buffer).

    Series without a venue (`mic=None`) use the previous session of `fallback_mic`.
    """
    today = now.astimezone(UTC).date()
    if not mic:
        return calendar.expected_session(fallback_mic, today)
    if calendar.is_session(mic, today):
        if now >= calendar.session_close_utc(mic, today) + timedelta(minutes=15):
            return today
    return calendar.expected_session(mic, today)


def plan_tasks(
    source: PullSource,
    targets: Sequence[FetchTarget],
    *,
    start: date,
    end: date,
    store: ReadStore | None = None,
    calendar: SessionCalendar,
    now: datetime | None = None,
    fallback_mic: str = "XNYS",
) -> list[FetchTask]:
    """Build FetchTasks grouped by `source.granularity` over missing sessions `(expected - stored)`.

    `fallback_mic` is the publication calendar for targets that carry no venue of their own.
    """
    now_utc = now or datetime.now(UTC)
    missing_by_target: list[tuple[FetchTarget, list[date]]] = []

    for tgt in targets:
        venue_end = min(end, completed_session_for(tgt.mic, calendar, now_utc, fallback_mic=fallback_mic))
        if start > venue_end:
            continue
        expected = calendar.sessions_in_range(tgt.mic or fallback_mic, start, venue_end)
        stored_dates: set[date] = set()
        effective_tgt = tgt
        if store is not None:
            bar_prov = bar_provider_for(source.name)
            try:
                cov = store.coverage(tgt.instrument_id, provider=bar_prov)
                if cov["min_date"] and "history_start" not in tgt.config:
                    effective_tgt = FetchTarget(
                        instrument_id=tgt.instrument_id,
                        symbol=tgt.symbol,
                        mic=tgt.mic,
                        currency=tgt.currency,
                        config={**tgt.config, "history_start": cov["min_date"]},
                    )
                stored_dates = {
                    b.trade_date
                    for b in store.raw_bars(tgt.instrument_id, start=start, end=venue_end, provider=bar_prov)
                }
            except InstrumentNotFoundError:
                stored_dates = set()
            if not stored_dates:
                point_prov = point_provider_for(source.name, tgt)
                for sid in point_series_candidates(tgt):
                    for fld in POINT_FIELDS:
                        pts = store.points(sid, fld, start=start, end=venue_end, providers=[point_prov])
                        if pts:
                            stored_dates.update(p.trade_date for p in pts)
                            break
                    if stored_dates:
                        break
        gaps = [d for d in expected if d not in stored_dates]
        if gaps:
            missing_by_target.append((effective_tgt, gaps))

    if not missing_by_target:
        return []

    if source.granularity == "venue_date":
        by_date: dict[date, list[FetchTarget]] = {}
        for tgt, gaps in missing_by_target:
            for d in gaps:
                by_date.setdefault(d, []).append(tgt)
        return [
            FetchTask(source_name=source.name, targets=tuple(by_date[d]), start_date=d, end_date=d)
            for d in sorted(by_date)
        ]

    if source.granularity == "symbol_batch":
        all_targets = tuple(t for t, _ in missing_by_target)
        min_d = min(gaps[0] for _, gaps in missing_by_target)
        max_d = max(gaps[-1] for _, gaps in missing_by_target)
        return [FetchTask(source_name=source.name, targets=all_targets, start_date=min_d, end_date=max_d)]

    # Default: symbol_range
    return [
        FetchTask(source_name=source.name, targets=(tgt,), start_date=gaps[0], end_date=gaps[-1])
        for tgt, gaps in missing_by_target
    ]
