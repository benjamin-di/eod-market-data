"""One sync engine for the CLI, the MCP server, and library callers (stdlib only).

Every task is fetched and stored on its own, so a failing source, series, or date never discards or
blocks the others. A provider that simply has not published yet is a normal outcome, not a failure.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from .calendars import SessionCalendar
from .db import MarketDB
from .models import (
    MarketDataError,
    ProviderNoDataError,
    ProviderRateLimitError,
    ProviderUnavailableError,
)
from .read import ReadStore
from .sources.base import FetchTarget, PullSource
from .sources.planner import (
    bar_provider_for,
    completed_session_for,
    plan_tasks,
    point_provider_for,
    point_series_candidates,
)
from .sources.registry import builtin_source, source_info

log = logging.getLogger(__name__)

SourceFactory = Callable[[str, SessionCalendar], PullSource]

# After this many outages in a row the rest of a source's tasks wait for the next sync.
MAX_CONSECUTIVE_TASK_FAILURES = 3


@dataclass
class SourceReport:
    """Outcome of syncing one source."""

    source: str
    tasks: int = 0
    bars_upserted: int = 0
    points_upserted: int = 0
    not_published: int = 0
    failed_tasks: int = 0
    skipped_tasks: int = 0
    backfilled_from: date | None = None
    error_code: str = ""
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.error_code

    def fail(self, exc: Exception) -> None:
        self.failed_tasks += 1
        if not self.error_code:
            self.error_code = exc.code if isinstance(exc, MarketDataError) else "internal_error"
            self.error = str(exc) if isinstance(exc, MarketDataError) else type(exc).__name__

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "tasks": self.tasks,
            "bars_upserted": self.bars_upserted,
            "points_upserted": self.points_upserted,
            "not_published": self.not_published,
            "failed_tasks": self.failed_tasks,
            "skipped_tasks": self.skipped_tasks,
        }
        if self.backfilled_from is not None:
            out["backfilled_from"] = self.backfilled_from.isoformat()
        if not self.ok:
            out["error"] = {"code": self.error_code, "message": self.error}
        return out


@dataclass
class SyncReport:
    """Outcome of one sync run across sources."""

    start: date
    end: date
    sources: dict[str, SourceReport] = field(default_factory=dict)

    @property
    def failed_sources(self) -> list[str]:
        return sorted(name for name, rep in self.sources.items() if not rep.ok)


def _is_not_published(exc: Exception, granularity: str) -> bool:
    if isinstance(exc, ProviderNoDataError):
        return True
    # Daily files are addressed by date: a missing file means that session has not been published.
    return granularity == "venue_date" and isinstance(exc, ProviderUnavailableError) and exc.status_code == 404


def run_sync(
    db: MarketDB,
    targets_by_source: Mapping[str, Sequence[FetchTarget]],
    *,
    start: date,
    end: date,
    calendar: SessionCalendar,
    now: datetime | None = None,
    backfill_from: date | None = None,
    source_factory: SourceFactory = builtin_source,
    workers: int = 1,
    should_stop: Callable[[], bool] = lambda: False,
) -> SyncReport:
    """Fetch and store missing sessions in `[start, end]` for every source.

    With `backfill_from`, a source that serves history and was never filled back to that date fetches
    the whole range once; the completed depth is remembered in the database.
    """
    now_utc = now or datetime.now(UTC)
    store = ReadStore.open(db.path)
    health = store.source_health()
    write_lock = threading.Lock()
    report = SyncReport(start=start, end=end)

    def sync_source(name: str) -> SourceReport:
        rep = SourceReport(name)
        info = source_info(name)
        backfill_start: date | None = None
        try:
            source = source_factory(name, calendar)
            filled = (health.get(name) or {}).get("backfilled_from")
            if (
                backfill_from is not None
                and backfill_from < start
                and info.has_history
                and source.granularity != "venue_date"
                and (filled is None or date.fromisoformat(filled) > backfill_from)
            ):
                backfill_start = backfill_from
            tasks = plan_tasks(
                source,
                targets_by_source[name],
                start=backfill_start or start,
                end=end,
                store=None if backfill_start else store,
                calendar=calendar,
                now=now_utc,
                fallback_mic=info.calendar_mic,
            )
            if source.granularity == "venue_date":
                tasks = tasks[::-1]  # today matters most, and an old broken file must not use up the attempts
            rep.tasks = len(tasks)
            failures_in_a_row = 0
            for idx, task in enumerate(tasks):
                if should_stop():
                    rep.skipped_tasks = len(tasks) - idx
                    break
                try:
                    batch = source.fetch(task)
                    with write_lock:
                        res = db.ingest(batch)
                except Exception as exc:
                    if _is_not_published(exc, source.granularity):
                        rep.not_published += 1
                        failures_in_a_row = 0
                        continue
                    log.warning("sync %s %s..%s failed: %s", name, task.start_date, task.end_date, exc)
                    rep.fail(exc)
                    # Only an unreachable provider is spared further requests; a bad file says nothing about the next.
                    failures_in_a_row = failures_in_a_row + 1 if isinstance(exc, ProviderUnavailableError) else 0
                    if isinstance(exc, ProviderRateLimitError) or failures_in_a_row >= MAX_CONSECUTIVE_TASK_FAILURES:
                        rep.skipped_tasks = len(tasks) - idx - 1
                        break
                    continue
                failures_in_a_row = 0
                rep.bars_upserted += res.bars_upserted
                rep.points_upserted += res.points_upserted
            if (
                backfill_start is not None
                and (rep.bars_upserted + rep.points_upserted) > 0
                and rep.ok
                and not rep.skipped_tasks
            ):
                rep.backfilled_from = backfill_start
        except Exception as exc:
            log.warning("sync %s failed: %s", name, exc)
            rep.fail(exc)
        if not (rep.ok and rep.skipped_tasks):  # an interrupted run says nothing about the source
            with write_lock:
                db.record_source_attempt(
                    name,
                    at=now_utc,
                    error_code=rep.error_code,
                    error=rep.error,
                    backfilled_from=rep.backfilled_from,
                )
        return rep

    names = [n for n in sorted(targets_by_source) if targets_by_source[n]]
    if workers <= 1 or len(names) <= 1:
        for name in names:
            if should_stop():
                break
            report.sources[name] = sync_source(name)
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for name, rep in zip(names, pool.map(sync_source, names), strict=True):
                report.sources[name] = rep
    return report


def source_status(
    store: ReadStore,
    targets_by_source: Mapping[str, Iterable[FetchTarget]],
    *,
    calendar: SessionCalendar,
    now: datetime | None = None,
    source_factory: SourceFactory = builtin_source,
) -> list[dict[str, Any]]:
    """Judge every source by the age of its data against its own publication calendar.

    A source is `overdue` when any of its series trails by more completed sessions than its normal
    publication lag allows. A failed attempt with current data stays `ok`: the next sync may fix it.
    """
    now_utc = now or datetime.now(UTC)
    oldest = now_utc.date() - timedelta(days=400)  # enough to call anything overdue; keeps calendars in range
    health = store.source_health()
    out: list[dict[str, Any]] = []
    for name in sorted(targets_by_source):
        info = source_info(name)
        source = source_factory(name, calendar)
        row = health.get(name) or {}
        provider_ids = [
            (tgt, bar_provider_for(point_provider_for(source.name, tgt))) for tgt in targets_by_source[name]
        ]
        judged: list[tuple[int, int, str, date | None]] = []
        for tgt, provider in provider_ids:
            latest = store.latest_observation(point_series_candidates(tgt), provider=provider)
            completed = completed_session_for(tgt.mic, calendar, now_utc, fallback_mic=info.calendar_mic)
            missing_from = max(latest or oldest, oldest) + timedelta(days=1)
            behind = (
                len(calendar.sessions_in_range(tgt.mic or info.calendar_mic, missing_from, completed))
                if missing_from <= completed
                else 0
            )
            if behind <= info.max_sessions_behind:
                severity = 0
            else:
                # Only a new subscription may be empty; old data is overdue even if never synced here.
                severity = 1 if latest is None and not row else 2
            judged.append((severity, behind, tgt.instrument_id, latest))
        if not judged:
            continue
        severity, behind, series, latest = max(judged, key=lambda j: j[:2])
        state = ("ok", "pending", "overdue")[severity]
        entry: dict[str, Any] = {
            "source": name,
            "state": state,
            "latest_date": latest.isoformat() if latest else None,
            "sessions_behind": behind if latest else None,
            "sessions_allowed": info.max_sessions_behind,
            "last_success_at": row.get("last_success_at"),
        }
        if state != "ok":
            entry["series"] = series
        if row.get("last_error_code"):
            entry["last_error"] = {
                "at": row["last_error_at"],
                "code": row["last_error_code"],
                "message": row["last_error"],
                "consecutive_failures": row["consecutive_failures"],
            }
        out.append(entry)
    return out
