"""Zero-dependency stdlib-only read path (`ReadStore`) for live WAL and immutable snapshots."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from .actions import adjust_bars
from .models import (
    CorporateAction,
    Identifier,
    Instrument,
    InstrumentNotFoundError,
    InvalidRangeError,
    ResolvedBar,
    ResolvedPoint,
    SnapshotError,
    ValidationError,
)
from .schema import verify_readable_schema

MAX_STALENESS_DAYS = 3650


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _validate_staleness(days: int) -> int:
    if isinstance(days, bool) or not isinstance(days, int) or not (0 <= days <= MAX_STALENESS_DAYS):
        raise ValidationError(f"max_staleness_days must be between 0 and {MAX_STALENESS_DAYS}, got {days!r}")
    return days


class ReadStore:
    """Read-only market-data reader (stdlib only, connection-per-call for thread safety).

    Use `ReadStore.open(path)` for live WAL databases (`mode=ro`) and
    `ReadStore.open_snapshot(path)` for `VACUUM INTO` artefacts (`mode=ro&immutable=1`).
    """

    def __init__(self, path: str | Path, *, immutable: bool = False) -> None:
        self.path = Path(path)
        self.immutable = immutable
        if not self.path.is_file():
            raise SnapshotError(f"Database file does not exist: {self.path}")
        with closing(self._connect()) as conn:
            verify_readable_schema(conn)

    @classmethod
    def open(cls, path: str | Path) -> ReadStore:
        """Open a live WAL SQLite database in read-only mode (`mode=ro`)."""
        return cls(path, immutable=False)

    @classmethod
    def open_snapshot(cls, path: str | Path) -> ReadStore:
        """Open a `VACUUM INTO` snapshot with `immutable=1` (safe on read-only mounts)."""
        return cls(path, immutable=True)

    def _connect(self) -> sqlite3.Connection:
        suffix = "mode=ro&immutable=1" if self.immutable else "mode=ro"
        uri = f"file:{self.path.resolve().as_posix()}?{suffix}"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn

    @contextmanager
    def _use_conn(self, conn: sqlite3.Connection | None) -> Iterator[sqlite3.Connection]:
        if conn is not None:
            yield conn
        else:
            with closing(self._connect()) as opened:
                yield opened

    def source_policy(self, scope: str = "default", *, _conn: sqlite3.Connection | None = None) -> list[str]:
        """Return ordered provider preference list for `scope`, falling back to `default`."""
        with self._use_conn(_conn) as conn:
            for candidate in (scope, "default"):
                row = conn.execute(
                    "SELECT providers_json FROM source_policy WHERE scope = ?",
                    (candidate,),
                ).fetchone()
                if row is not None:
                    return list(json.loads(row["providers_json"]))
        return ["manual"]

    def list_instruments(self, *, kind: str | None = None) -> list[Instrument]:
        with closing(self._connect()) as conn:
            if kind is not None:
                rows = conn.execute(
                    "SELECT * FROM instruments WHERE kind = ? ORDER BY instrument_id",
                    (kind,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM instruments ORDER BY instrument_id").fetchall()
        return [
            Instrument(
                instrument_id=r["instrument_id"],
                kind=r["kind"],
                price_unit=r["price_unit"],
                currency=r["currency"],
                mic=r["mic"],
                name=r["name"],
                meta=json.loads(r["meta_json"]),
            )
            for r in rows
        ]

    def get_instrument(self, instrument_id: str, *, _conn: sqlite3.Connection | None = None) -> Instrument:
        with self._use_conn(_conn) as conn:
            row = conn.execute(
                "SELECT * FROM instruments WHERE instrument_id = ?",
                (instrument_id,),
            ).fetchone()
        if row is None:
            raise InstrumentNotFoundError(f"Unknown instrument: {instrument_id!r}")
        return Instrument(
            instrument_id=row["instrument_id"],
            kind=row["kind"],
            price_unit=row["price_unit"],
            currency=row["currency"],
            mic=row["mic"],
            name=row["name"],
            meta=json.loads(row["meta_json"]),
        )

    def get_identifiers(self, instrument_id: str, *, scheme: str | None = None) -> list[Identifier]:
        with closing(self._connect()) as conn:
            if scheme is not None:
                rows = conn.execute(
                    """
                    SELECT * FROM identifiers
                    WHERE instrument_id = ? AND scheme = ?
                    ORDER BY valid_from
                    """,
                    (instrument_id, scheme),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM identifiers
                    WHERE instrument_id = ?
                    ORDER BY scheme, valid_from
                    """,
                    (instrument_id,),
                ).fetchall()
        return [
            Identifier(
                instrument_id=r["instrument_id"],
                scheme=r["scheme"],
                value=r["value"],
                valid_from=r["valid_from"],
                config=json.loads(r["config_json"]),
            )
            for r in rows
        ]

    def raw_bars(
        self,
        instrument_id: str,
        *,
        start: date | None = None,
        end: date | None = None,
        provider: str | None = None,
        _conn: sqlite3.Connection | None = None,
    ) -> list[ResolvedBar]:
        if start and end and start > end:
            raise InvalidRangeError(f"start ({start}) > end ({end})")
        s_iso = start.isoformat() if start is not None else None
        e_iso = end.isoformat() if end is not None else None
        with self._use_conn(_conn) as conn:
            inst = self.get_instrument(instrument_id, _conn=conn)
            rows = conn.execute(
                """
                SELECT * FROM eod_bars
                WHERE instrument_id = ?
                  AND (? IS NULL OR trade_date >= ?)
                  AND (? IS NULL OR trade_date <= ?)
                  AND (? IS NULL OR provider = ?)
                ORDER BY trade_date, provider
                """,
                (instrument_id, s_iso, s_iso, e_iso, e_iso, provider, provider),
            ).fetchall()
        return [
            ResolvedBar(
                instrument_id=r["instrument_id"],
                trade_date=date.fromisoformat(r["trade_date"]),
                provider=r["provider"],
                basis=r["basis"],
                currency=inst.currency,
                price_unit=inst.price_unit,
                open=r["open"],
                high=r["high"],
                low=r["low"],
                close=r["close"],
                volume=r["volume"],
                is_final=bool(r["is_final"]),
                adjustment_mode="raw",
            )
            for r in rows
        ]

    def actions(
        self,
        instrument_id: str,
        *,
        kind: str | None = None,
        provider: str | None = None,
        _conn: sqlite3.Connection | None = None,
    ) -> list[CorporateAction]:
        with self._use_conn(_conn) as conn:
            rows = conn.execute(
                """
                SELECT * FROM corporate_actions
                WHERE instrument_id = ?
                  AND (? IS NULL OR kind = ?)
                  AND (? IS NULL OR provider = ?)
                ORDER BY action_date, kind, provider
                """,
                (instrument_id, kind, kind, provider, provider),
            ).fetchall()
        return [
            CorporateAction(
                instrument_id=r["instrument_id"],
                action_date=date.fromisoformat(r["action_date"]),
                kind=r["kind"],
                provider=r["provider"],
                ratio_num=r["ratio_num"],
                ratio_den=r["ratio_den"],
                amount=r["amount"],
                currency=r["currency"],
                unit_basis=r["unit_basis"],
                pay_date=date.fromisoformat(r["pay_date"]) if r["pay_date"] else None,
                status=r["status"],
            )
            for r in rows
        ]

    def _pick_by_preference(self, by_provider: dict[str, Any], order: Sequence[str]) -> Any:
        for prov in order:
            if prov in by_provider:
                return by_provider[prov]
        return by_provider[sorted(by_provider)[0]]

    def _resolve_actions(
        self,
        instrument_id: str,
        *,
        providers: Sequence[str] | None = None,
        _conn: sqlite3.Connection | None = None,
    ) -> list[CorporateAction]:
        """Deduplicate corporate actions per `(action_date, kind)` using policy or caller preference."""
        with self._use_conn(_conn) as conn:
            all_actions = self.actions(instrument_id, _conn=conn)
            if not all_actions:
                return []
            policy = self.source_policy("corporate_actions", _conn=conn)
        order = [*providers, *(p for p in policy if p not in providers)] if providers is not None else policy
        grouped: dict[tuple[date, str], dict[str, CorporateAction]] = {}
        for act in all_actions:
            grouped.setdefault((act.action_date, act.kind), {})[act.provider] = act
        return [self._pick_by_preference(grouped[key], order) for key in sorted(grouped)]

    def series(
        self,
        instrument_id: str,
        *,
        start: date | None = None,
        end: date | None = None,
        providers: Sequence[str] | None = None,
        adjustment: str = "split",
    ) -> list[ResolvedBar]:
        """Resolve canonical EOD bar series for `instrument_id` using policy or caller preference."""
        with closing(self._connect()) as conn:
            raw = self.raw_bars(instrument_id, start=start, end=end, _conn=conn)
            if not raw:
                return []
            order = list(providers) if providers is not None else self.source_policy("bars", _conn=conn)
            if providers is not None:
                allowed = set(order)
                raw = [b for b in raw if b.provider in allowed]
                if not raw:
                    return []

            by_date: dict[date, dict[str, ResolvedBar]] = {}
            for bar in raw:
                by_date.setdefault(bar.trade_date, {})[bar.provider] = bar

            resolved = [self._pick_by_preference(by_date[d], order) for d in sorted(by_date)]
            inst_actions = self._resolve_actions(instrument_id, providers=providers, _conn=conn)
        return adjust_bars(resolved, inst_actions, adjustment=adjustment)

    def _latest_on_conn(
        self,
        conn: sqlite3.Connection,
        inst: Instrument,
        order: Sequence[str],
        allowed: set[str] | None,
    ) -> ResolvedBar | None:
        if allowed is None:
            rows = conn.execute(
                """
                SELECT * FROM eod_bars
                WHERE instrument_id = ?
                  AND trade_date = (SELECT MAX(trade_date) FROM eod_bars WHERE instrument_id = ?)
                ORDER BY provider ASC
                """,
                (inst.instrument_id, inst.instrument_id),
            ).fetchall()
        else:
            if not allowed:
                return None
            prov_json = json.dumps(sorted(allowed))
            rows = conn.execute(
                """
                SELECT * FROM eod_bars
                WHERE instrument_id = ?
                  AND provider IN (SELECT value FROM json_each(?))
                  AND trade_date = (
                      SELECT MAX(trade_date) FROM eod_bars
                      WHERE instrument_id = ? AND provider IN (SELECT value FROM json_each(?))
                  )
                ORDER BY provider ASC
                """,
                (inst.instrument_id, prov_json, inst.instrument_id, prov_json),
            ).fetchall()
        if not rows:
            return None
        by_prov = {
            r["provider"]: ResolvedBar(
                instrument_id=r["instrument_id"],
                trade_date=date.fromisoformat(r["trade_date"]),
                provider=r["provider"],
                basis=r["basis"],
                currency=inst.currency,
                price_unit=inst.price_unit,
                open=r["open"],
                high=r["high"],
                low=r["low"],
                close=r["close"],
                volume=r["volume"],
                is_final=bool(r["is_final"]),
                adjustment_mode="latest",
            )
            for r in rows
        }
        return self._pick_by_preference(by_prov, order)

    def latest(self, instrument_id: str, *, providers: Sequence[str] | None = None) -> ResolvedBar | None:
        """Return the latest EOD bar for `instrument_id` without stitching historical adjustment bases."""
        with closing(self._connect()) as conn:
            inst = self.get_instrument(instrument_id, _conn=conn)
            order = list(providers) if providers is not None else self.source_policy("bars", _conn=conn)
            allowed = set(order) if providers is not None else None
            return self._latest_on_conn(conn, inst, order, allowed)

    def latest_batch(
        self,
        instrument_ids: Sequence[str],
        *,
        providers: Sequence[str] | None = None,
    ) -> tuple[dict[str, tuple[Instrument, ResolvedBar | None]], list[str]]:
        """Fetch latest EOD bars for multiple instruments over a single SQLite connection."""
        unique_ids = list(dict.fromkeys(instrument_ids))
        if not unique_ids:
            return ({}, [])
        found: dict[str, tuple[Instrument, ResolvedBar | None]] = {}
        missing: list[str] = []
        with closing(self._connect()) as conn:
            order = list(providers) if providers is not None else self.source_policy("bars", _conn=conn)
            allowed = set(order) if providers is not None else None
            inst_rows = conn.execute(
                "SELECT * FROM instruments WHERE instrument_id IN (SELECT value FROM json_each(?))",
                (json.dumps(unique_ids),),
            ).fetchall()
            inst_by_id = {
                r["instrument_id"]: Instrument(
                    instrument_id=r["instrument_id"],
                    kind=r["kind"],
                    price_unit=r["price_unit"],
                    currency=r["currency"],
                    mic=r["mic"],
                    name=r["name"],
                    meta=json.loads(r["meta_json"]),
                )
                for r in inst_rows
            }
            for iid in unique_ids:
                inst = inst_by_id.get(iid)
                if inst is None:
                    missing.append(iid)
                else:
                    found[iid] = (inst, self._latest_on_conn(conn, inst, order, allowed))
        return (found, missing)

    def points(
        self,
        series_id: str,
        field: str,
        *,
        start: date | None = None,
        end: date | None = None,
        providers: Sequence[str] | None = None,
        _conn: sqlite3.Connection | None = None,
    ) -> list[ResolvedPoint]:
        """Resolve canonical dated scalar points for `(series_id, field)`."""
        if start and end and start > end:
            raise InvalidRangeError(f"start ({start}) > end ({end})")
        s_iso = start.isoformat() if start is not None else None
        e_iso = end.isoformat() if end is not None else None
        with self._use_conn(_conn) as conn:
            rows = conn.execute(
                """
                SELECT * FROM eod_points
                WHERE series_id = ? AND field = ?
                  AND (? IS NULL OR trade_date >= ?)
                  AND (? IS NULL OR trade_date <= ?)
                ORDER BY trade_date, provider
                """,
                (series_id, field, s_iso, s_iso, e_iso, e_iso),
            ).fetchall()
            if not rows:
                return []
            order = list(providers) if providers is not None else self.source_policy(field, _conn=conn)
        allowed = set(order) if providers is not None else None
        by_date: dict[date, dict[str, ResolvedPoint]] = {}
        for r in rows:
            if allowed is not None and r["provider"] not in allowed:
                continue
            d = date.fromisoformat(r["trade_date"])
            by_date.setdefault(d, {})[r["provider"]] = ResolvedPoint(
                series_id=r["series_id"],
                trade_date=d,
                provider=r["provider"],
                field=r["field"],
                value=r["value"],
                is_final=bool(r["is_final"]),
            )
        return [self._pick_by_preference(by_date[d], order) for d in sorted(by_date)]

    def fx_rate(
        self,
        base_ccy: str,
        quote_ccy: str,
        on: date,
        *,
        providers: Sequence[str] | None = None,
        max_staleness_days: int = 7,
        _conn: sqlite3.Connection | None = None,
    ) -> tuple[float, date, str] | None:
        """Return `(units_of_quote_per_1_base, obs_date, provider)` checking direct and inverse pairs."""
        staleness = _validate_staleness(max_staleness_days)
        base = base_ccy.strip().upper()
        quote = quote_ccy.strip().upper()
        if base == quote:
            return (1.0, on, "identity")
        floor = on - timedelta(days=staleness)
        with self._use_conn(_conn) as conn:
            direct = self.points(f"{base}/{quote}", "fx_rate", start=floor, end=on, providers=providers, _conn=conn)
            if direct:
                pt = direct[-1]
                return (pt.value, pt.trade_date, pt.provider)
            inverse = self.points(f"{quote}/{base}", "fx_rate", start=floor, end=on, providers=providers, _conn=conn)
            if inverse:
                pt = inverse[-1]
                return (1.0 / pt.value, pt.trade_date, f"{pt.provider} (inverted)")
        return None

    def fx_rates_batch(
        self,
        pairs: Sequence[tuple[str, str]],
        on: date,
        *,
        providers: Sequence[str] | None = None,
        max_staleness_days: int = 7,
    ) -> dict[tuple[str, str], tuple[float, date, str] | None]:
        """Resolve multiple FX pairs over a single SQLite connection."""
        unique_pairs = list(dict.fromkeys((b.strip().upper(), q.strip().upper()) for b, q in pairs))
        if not unique_pairs:
            return {}
        out: dict[tuple[str, str], tuple[float, date, str] | None] = {}
        with closing(self._connect()) as conn:
            for base, quote in unique_pairs:
                out[(base, quote)] = self.fx_rate(
                    base, quote, on, providers=providers, max_staleness_days=max_staleness_days, _conn=conn
                )
        return out

    def yield_curve(
        self,
        curve_id: str,
        on: date,
        *,
        providers: Sequence[str] | None = None,
        max_staleness_days: int = 7,
    ) -> tuple[dict[str, float], date | None]:
        """Return `({tenor: yield_decimal}, curve_date)` for all published tenors of `curve_id`."""
        clean_curve = curve_id.strip()
        if not clean_curve or ":" in clean_curve:
            raise ValidationError(f"Invalid curve_id: {curve_id!r}")
        staleness = _validate_staleness(max_staleness_days)
        floor = on - timedelta(days=staleness)
        prefix = f"{clean_curve}:"
        like_pattern = _escape_like(prefix) + "%"
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT series_id, trade_date, provider, value
                FROM eod_points
                WHERE field = 'yield_pct'
                  AND series_id LIKE ? ESCAPE '\\'
                  AND trade_date >= ? AND trade_date <= ?
                ORDER BY trade_date DESC, series_id
                """,
                (like_pattern, floor.isoformat(), on.isoformat()),
            ).fetchall()
        if not rows:
            return ({}, None)
        order = list(providers) if providers is not None else self.source_policy("yield_pct")
        allowed = set(order) if providers is not None else None
        filtered = [r for r in rows if allowed is None or r["provider"] in allowed]
        if not filtered:
            return ({}, None)
        latest_date = max(date.fromisoformat(r["trade_date"]) for r in filtered)
        by_tenor: dict[str, dict[str, float]] = {}
        for r in filtered:
            if date.fromisoformat(r["trade_date"]) != latest_date:
                continue
            tenor = r["series_id"][len(prefix) :]
            by_tenor.setdefault(tenor, {})[r["provider"]] = float(r["value"])
        curve = {tenor: self._pick_by_preference(provs, order) for tenor, provs in sorted(by_tenor.items())}
        return (curve, latest_date)

    def coverage(self, instrument_id: str, *, provider: str | None = None) -> dict[str, Any]:
        """Summarize stored bar dates and providers for `instrument_id`."""
        self.get_instrument(instrument_id)
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS n, MIN(trade_date) AS min_d, MAX(trade_date) AS max_d
                FROM eod_bars
                WHERE instrument_id = ?
                  AND (? IS NULL OR provider = ?)
                """,
                (instrument_id, provider, provider),
            ).fetchone()
            provs = [
                r["provider"]
                for r in conn.execute(
                    "SELECT DISTINCT provider FROM eod_bars WHERE instrument_id = ? ORDER BY provider",
                    (instrument_id,),
                ).fetchall()
            ]
        return {
            "instrument_id": instrument_id,
            "bars": int(row["n"]),
            "min_date": row["min_d"],
            "max_date": row["max_d"],
            "providers": provs,
        }

    def summary(self) -> dict[str, Any]:
        """Compact database-wide summary for CLI `inspect` and service health."""
        with closing(self._connect()) as conn:
            inst_n = int(conn.execute("SELECT COUNT(*) FROM instruments").fetchone()[0])
            bar_row = conn.execute(
                "SELECT COUNT(*) AS n, MIN(trade_date) AS min_d, MAX(trade_date) AS max_d FROM eod_bars"
            ).fetchone()
            pt_n = int(conn.execute("SELECT COUNT(*) FROM eod_points").fetchone()[0])
            act_n = int(conn.execute("SELECT COUNT(*) FROM corporate_actions").fetchone()[0])
            run_n = int(conn.execute("SELECT COUNT(*) FROM ingest_runs").fetchone()[0])
            providers = [
                r[0]
                for r in conn.execute(
                    """
                    SELECT DISTINCT provider FROM eod_bars
                    UNION SELECT DISTINCT provider FROM eod_points
                    ORDER BY 1
                    """
                ).fetchall()
            ]
        return {
            "instruments": inst_n,
            "bars": int(bar_row["n"]),
            "points": pt_n,
            "corporate_actions": act_n,
            "ingest_runs": run_n,
            "min_bar_date": bar_row["min_d"],
            "max_bar_date": bar_row["max_d"],
            "providers": providers,
        }

    def search(
        self,
        query: str,
        *,
        kind: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Tokenized, wildcard-escaped local search across instruments, identifiers, and eod_points."""
        import re

        from .symbology import SERIES_PREFIX_DESCRIPTIONS

        tokens = [t for t in re.split(r"[\s]+", query.strip().lower()) if t]
        if not tokens:
            return []

        results: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        with closing(self._connect()) as conn:
            # 1. Search instruments + identifiers
            inst_rows = conn.execute(
                """
                SELECT i.instrument_id, i.kind, i.price_unit, i.currency, i.mic, i.name,
                       GROUP_CONCAT(id.scheme || ':' || id.value, ' ') AS idents,
                       MIN(b.trade_date) AS min_d, MAX(b.trade_date) AS max_d
                FROM instruments i
                LEFT JOIN identifiers id ON id.instrument_id = i.instrument_id
                LEFT JOIN eod_bars b ON b.instrument_id = i.instrument_id
                WHERE (? IS NULL OR i.kind = ?)
                GROUP BY i.instrument_id
                ORDER BY i.instrument_id
                """,
                (kind, kind),
            ).fetchall()
            for r in inst_rows:
                iid = r["instrument_id"]
                desc = next((d for pfx, d in SERIES_PREFIX_DESCRIPTIONS.items() if iid.startswith(pfx)), "")
                hay = " ".join(
                    [iid, r["name"] or "", r["idents"] or "", r["currency"] or "", r["mic"] or "", desc]
                ).lower()
                if all(tok in hay for tok in tokens):
                    seen_ids.add(iid)
                    results.append(
                        {
                            "id": iid,
                            "record_type": "instrument",
                            "kind": r["kind"],
                            "name": r["name"] or desc or iid,
                            "currency": r["currency"],
                            "mic": r["mic"],
                            "price_unit": r["price_unit"],
                            "min_date": r["min_d"],
                            "max_date": r["max_d"],
                        }
                    )
                    if len(results) >= limit:
                        return results

            # 2. Search distinct eod_points series not already matched above
            if kind is None or kind in {"rate", "fx", "bond"}:
                first_like = f"%{_escape_like(tokens[0])}%"
                pt_rows = conn.execute(
                    """
                    SELECT series_id, field, MIN(trade_date) AS min_d, MAX(trade_date) AS max_d
                    FROM eod_points
                    GROUP BY series_id, field
                    ORDER BY series_id
                    """
                ).fetchall()
                _ = first_like  # full distinct series set is small (hundreds); match tokens + friendly descriptions
                for r in pt_rows:
                    sid = r["series_id"]
                    if sid in seen_ids:
                        continue
                    desc = next((d for pfx, d in SERIES_PREFIX_DESCRIPTIONS.items() if sid.startswith(pfx)), "")
                    if not desc and r["field"] == "fx_rate":
                        desc = f"FX Rate {sid}"
                    hay = f"{sid} {r['field']} {desc}".lower()
                    if all(tok in hay for tok in tokens):
                        seen_ids.add(sid)
                        results.append(
                            {
                                "id": sid,
                                "record_type": "point",
                                "kind": "fx" if r["field"] == "fx_rate" else "rate",
                                "field": r["field"],
                                "name": desc or sid,
                                "currency": "",
                                "mic": None,
                                "min_date": r["min_d"],
                                "max_date": r["max_d"],
                            }
                        )
                        if len(results) >= limit:
                            return results
        return results
