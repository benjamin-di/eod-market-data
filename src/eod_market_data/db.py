"""Write-side SQLite MarketDB with one transactional `ingest(Batch)` door (stdlib only)."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from collections.abc import Sequence
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path

from .models import (
    BasisMismatchError,
    Batch,
    CorporateAction,
    IngestResult,
    SnapshotError,
    ValidationError,
)
from .schema import ensure_schema


def _merge_same_day_actions(actions: Sequence[CorporateAction]) -> list[CorporateAction]:
    """Collapse a provider's same-day actions into the one row the schema keys on.

    Distinct dividends (a regular plus a special) are summed; exact repeats count once. Anything that
    cannot be added up is rejected, because the later row would otherwise silently replace the earlier.
    """
    merged: dict[tuple[str, date, str, str], CorporateAction] = {}
    for act in dict.fromkeys(actions):
        key = (act.instrument_id, act.action_date, act.kind, act.provider)
        prev = merged.get(key)
        if prev is None:
            merged[key] = act
            continue
        same_terms = (prev.currency, prev.unit_basis, prev.status) == (act.currency, act.unit_basis, act.status)
        if act.kind != "dividend" or not same_terms:
            raise ValidationError(
                f"Conflicting {act.kind} actions for {act.instrument_id} on {act.action_date} from {act.provider!r}"
            )
        assert prev.amount is not None and act.amount is not None
        pay_date = prev.pay_date if prev.pay_date == act.pay_date else None
        merged[key] = replace(prev, amount=prev.amount + act.amount, pay_date=pay_date)
    return list(merged.values())


def _validate_yahoo_replace_windows(conn: sqlite3.Connection, batch: Batch) -> None:
    """Check all windows against the original history before deleting even one row."""
    for rw in batch.replace_windows:
        if rw.provider != "yfinance":
            continue
        incoming = {
            bar.trade_date.isoformat(): bar.basis
            for bar in batch.bars
            if bar.instrument_id == rw.instrument_id
            and bar.provider == rw.provider
            and rw.start_date <= bar.trade_date <= rw.end_date
        }
        if not incoming:
            raise ValidationError(f"Empty Yahoo replacement for {rw.instrument_id!r} ({rw.start_date}..{rw.end_date})")

        for trade_date, basis in conn.execute(
            """
            SELECT trade_date, basis FROM eod_bars
            WHERE instrument_id = ? AND provider = ? AND trade_date BETWEEN ? AND ?
            """,
            (rw.instrument_id, rw.provider, rw.start_date.isoformat(), rw.end_date.isoformat()),
        ):
            if trade_date not in incoming:
                raise ValidationError(f"Yahoo replacement for {rw.instrument_id!r} is missing {trade_date}")
            if incoming[trade_date] != basis:
                raise BasisMismatchError(f"Yahoo replacement for {rw.instrument_id!r} changes basis on {trade_date}")


class MarketDB:
    """SQLite EOD market-data store (WAL mode, transactional batch ingestion)."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as conn:
            ensure_schema(conn)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA synchronous = NORMAL")
        return conn

    def set_source_policy(self, scope: str, providers: Sequence[str]) -> None:
        """Persist an ordered provider preference list for `scope` (e.g. 'default', 'bars', 'fx')."""
        clean_scope = scope.strip()
        if not clean_scope:
            raise ValidationError("scope must be non-empty")
        clean_providers = [p.strip() for p in providers if p and p.strip()]
        if not clean_providers:
            raise ValidationError("providers policy must contain at least one provider")
        with closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT INTO source_policy (scope, providers_json)
                VALUES (?, ?)
                ON CONFLICT(scope) DO UPDATE SET providers_json = excluded.providers_json
                """,
                (clean_scope, json.dumps(clean_providers)),
            )
            conn.commit()

    def ensure_source_policy(self, scope: str, providers: Sequence[str]) -> bool:
        """Seed a default provider preference list for `scope` only if none is set yet."""
        clean_scope = scope.strip()
        if not clean_scope:
            raise ValidationError("scope must be non-empty")
        clean_providers = [p.strip() for p in providers if p and p.strip()]
        if not clean_providers:
            raise ValidationError("providers policy must contain at least one provider")
        with closing(self._connect()) as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO source_policy (scope, providers_json)
                VALUES (?, ?)
                """,
                (clean_scope, json.dumps(clean_providers)),
            )
            conn.commit()
            return cur.rowcount > 0

    def ingest(self, batch: Batch) -> IngestResult:
        """Validate and atomically ingest a Batch under a single `ingest_runs` audit record."""
        started_at = datetime.now(UTC).isoformat(timespec="seconds")
        with closing(self._connect()) as conn:
            try:
                cur = conn.execute(
                    """
                    INSERT INTO ingest_runs (source, started_at, payload_sha256, status)
                    VALUES (?, ?, ?, 'ok')
                    """,
                    (batch.source, started_at, batch.payload_sha256),
                )
                run_id = int(cur.lastrowid)

                # 1. Instruments
                for inst in batch.instruments:
                    conn.execute(
                        """
                        INSERT INTO instruments (
                            instrument_id, kind, price_unit, currency, mic, name, meta_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(instrument_id) DO UPDATE SET
                            kind       = excluded.kind,
                            price_unit = excluded.price_unit,
                            currency   = excluded.currency,
                            mic        = excluded.mic,
                            name       = excluded.name,
                            meta_json  = excluded.meta_json
                        """,
                        (
                            inst.instrument_id,
                            inst.kind,
                            inst.price_unit,
                            inst.currency,
                            inst.mic,
                            inst.name,
                            json.dumps(inst.meta, sort_keys=True),
                        ),
                    )

                # 2. Identifiers
                for ident in batch.identifiers:
                    conn.execute(
                        """
                        INSERT INTO identifiers (
                            instrument_id, scheme, valid_from, value, config_json
                        ) VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(instrument_id, scheme, valid_from) DO UPDATE SET
                            value       = excluded.value,
                            config_json = excluded.config_json
                        """,
                        (
                            ident.instrument_id,
                            ident.scheme,
                            ident.valid_from,
                            ident.value,
                            json.dumps(ident.config, sort_keys=True),
                        ),
                    )

                # 3. Atomic lookback replacement windows (e.g. split_adjusted provider post-split)
                _validate_yahoo_replace_windows(conn, batch)
                bars_replaced = 0
                for rw in batch.replace_windows:
                    res = conn.execute(
                        """
                        DELETE FROM eod_bars
                        WHERE instrument_id = ? AND provider = ?
                          AND trade_date >= ? AND trade_date <= ?
                        """,
                        (
                            rw.instrument_id,
                            rw.provider,
                            rw.start_date.isoformat(),
                            rw.end_date.isoformat(),
                        ),
                    )
                    bars_replaced += res.rowcount

                # 4. Enforce provider-immutable adjustment basis per (instrument_id, provider)
                if batch.bars:
                    seen_basis: dict[tuple[str, str], str] = {}
                    for bar in batch.bars:
                        key = (bar.instrument_id, bar.provider)
                        prev = seen_basis.get(key)
                        if prev is not None and prev != bar.basis:
                            raise BasisMismatchError(f"Batch mixes bases {prev!r} and {bar.basis!r} for {key}")
                        seen_basis[key] = bar.basis
                    for (inst_id, prov), basis in seen_basis.items():
                        row = conn.execute(
                            """
                            SELECT basis FROM eod_bars
                            WHERE instrument_id = ? AND provider = ?
                            LIMIT 1
                            """,
                            (inst_id, prov),
                        ).fetchone()
                        if row is not None and row["basis"] != basis:
                            raise BasisMismatchError(
                                f"Provider {prov!r} for {inst_id!r} already stores {row['basis']!r} "
                                f"bars; cannot ingest {basis!r} bars"
                            )

                # 5. Upsert bars
                for bar in batch.bars:
                    conn.execute(
                        """
                        INSERT INTO eod_bars (
                            instrument_id, trade_date, provider,
                            open, high, low, close, volume,
                            basis, is_final, run_id
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(instrument_id, trade_date, provider) DO UPDATE SET
                            open     = excluded.open,
                            high     = excluded.high,
                            low      = excluded.low,
                            close    = excluded.close,
                            volume   = excluded.volume,
                            basis    = excluded.basis,
                            is_final = excluded.is_final,
                            run_id   = excluded.run_id
                        """,
                        (
                            bar.instrument_id,
                            bar.trade_date.isoformat(),
                            bar.provider,
                            bar.open,
                            bar.high,
                            bar.low,
                            bar.close,
                            bar.volume,
                            bar.basis,
                            1 if bar.is_final else 0,
                            run_id,
                        ),
                    )

                # 6. Upsert points
                for pt in batch.points:
                    conn.execute(
                        """
                        INSERT INTO eod_points (
                            series_id, trade_date, provider, field, value, is_final, run_id
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(series_id, trade_date, provider, field) DO UPDATE SET
                            value    = excluded.value,
                            is_final = excluded.is_final,
                            run_id   = excluded.run_id
                        """,
                        (
                            pt.series_id,
                            pt.trade_date.isoformat(),
                            pt.provider,
                            pt.field,
                            pt.value,
                            1 if pt.is_final else 0,
                            run_id,
                        ),
                    )

                # 7. Upsert corporate actions
                for act in _merge_same_day_actions(batch.actions):
                    conn.execute(
                        """
                        INSERT INTO corporate_actions (
                            instrument_id, action_date, kind, provider,
                            ratio_num, ratio_den, amount, currency,
                            unit_basis, pay_date, status, run_id
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(instrument_id, action_date, kind, provider) DO UPDATE SET
                            ratio_num  = excluded.ratio_num,
                            ratio_den  = excluded.ratio_den,
                            amount     = excluded.amount,
                            currency   = excluded.currency,
                            unit_basis = excluded.unit_basis,
                            pay_date   = excluded.pay_date,
                            status     = excluded.status,
                            run_id     = excluded.run_id
                        """,
                        (
                            act.instrument_id,
                            act.action_date.isoformat(),
                            act.kind,
                            act.provider,
                            act.ratio_num,
                            act.ratio_den,
                            act.amount,
                            act.currency,
                            act.unit_basis,
                            act.pay_date.isoformat() if act.pay_date else None,
                            act.status,
                            run_id,
                        ),
                    )

                conn.commit()
                return IngestResult(
                    run_id=run_id,
                    source=batch.source,
                    instruments_upserted=len(batch.instruments),
                    identifiers_upserted=len(batch.identifiers),
                    bars_upserted=len(batch.bars),
                    points_upserted=len(batch.points),
                    actions_upserted=len(batch.actions),
                    bars_replaced=bars_replaced,
                )
            except Exception:
                conn.rollback()
                self._insert_failed_run(conn, batch.source, started_at, batch.payload_sha256)
                raise

    @staticmethod
    def _insert_failed_run(conn: sqlite3.Connection, source: str, started_at: str, payload_sha256: str = "") -> None:
        conn.execute(
            "INSERT INTO ingest_runs (source, started_at, payload_sha256, status) VALUES (?, ?, ?, 'failed')",
            (source, started_at, payload_sha256),
        )
        conn.commit()

    def record_source_attempt(
        self,
        source: str,
        *,
        at: datetime,
        error_code: str = "",
        error: str = "",
        backfilled_from: date | None = None,
    ) -> None:
        """Persist the outcome of one sync attempt for `source` (success when `error_code` is empty)."""
        stamp = at.astimezone(UTC).isoformat(timespec="seconds")
        failed = bool(error_code)
        with closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT INTO source_health (
                    source, last_attempt_at, last_success_at, last_error_at,
                    last_error_code, last_error, consecutive_failures, backfilled_from
                ) VALUES (:source, :at, :ok_at, :err_at, :code, :error, :failed, :backfilled)
                ON CONFLICT(source) DO UPDATE SET
                    last_attempt_at      = excluded.last_attempt_at,
                    last_success_at      = COALESCE(excluded.last_success_at, last_success_at),
                    last_error_at        = COALESCE(excluded.last_error_at, last_error_at),
                    last_error_code      = excluded.last_error_code,
                    last_error           = excluded.last_error,
                    consecutive_failures = CASE WHEN :failed THEN consecutive_failures + 1 ELSE 0 END,
                    backfilled_from      = COALESCE(excluded.backfilled_from, backfilled_from)
                """,
                {
                    "source": source,
                    "at": stamp,
                    "ok_at": None if failed else stamp,
                    "err_at": stamp if failed else None,
                    "code": error_code,
                    "error": error[:300],
                    "failed": int(failed),
                    "backfilled": backfilled_from.isoformat() if backfilled_from else None,
                },
            )
            conn.commit()

    def export_snapshot(self, dest: str | Path, *, overwrite: bool = False) -> Path:
        """Create an atomic, self-contained DELETE-journal snapshot safe for `immutable=1` / `:ro` mounts."""
        target = Path(dest).resolve()
        if target == self.path.resolve():
            raise SnapshotError("Snapshot destination must differ from live database path")
        if target.exists() and not overwrite:
            raise SnapshotError(f"Snapshot destination already exists: {target}")
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".snap-", suffix=".sqlite3", dir=target.parent)
        os.close(fd)
        tmp_path = Path(tmp_name)
        tmp_path.unlink(missing_ok=True)
        try:
            with closing(self._connect()) as conn:
                conn.execute("VACUUM INTO ?", (str(tmp_path),))
            with closing(sqlite3.connect(str(tmp_path), timeout=5.0)) as snap_conn:
                snap_conn.execute("PRAGMA journal_mode = DELETE")
                snap_conn.commit()
            os.replace(tmp_path, target)
            return target
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
