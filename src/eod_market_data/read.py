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
from .fx import FxBook, candidate_series_ids, normalize_ccy
from .models import (
    POINT_FIELDS,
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

    def source_health(self) -> dict[str, dict[str, Any]]:
        """Return persisted sync outcomes per source (empty for databases written before 0.12)."""
        with closing(self._connect()) as conn:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'source_health'"
            ).fetchone()
            rows = conn.execute("SELECT * FROM source_health ORDER BY source").fetchall() if exists else []
        return {r["source"]: dict(r) for r in rows}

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
        on: date | None = None,
        *,
        providers: Sequence[str] | None = None,
        adjustment: str = "split",
    ) -> ResolvedBar | None:
        prov_json = json.dumps(sorted(allowed)) if allowed is not None else None
        on_iso = on.isoformat() if on is not None else None
        rows = conn.execute(
            """
            SELECT * FROM eod_bars
            WHERE instrument_id = :inst
              AND (:provs IS NULL OR provider IN (SELECT value FROM json_each(:provs)))
              AND trade_date = (
                  SELECT MAX(trade_date) FROM eod_bars
                  WHERE instrument_id = :inst
                    AND (:provs IS NULL OR provider IN (SELECT value FROM json_each(:provs)))
                    AND (:on IS NULL OR trade_date <= :on)
              )
            ORDER BY provider ASC
            """,
            {"inst": inst.instrument_id, "provs": prov_json, "on": on_iso},
        ).fetchall()
        if not rows:
            return None
        raw_mode = "as_traded" if adjustment == "as_traded" else "latest"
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
                adjustment_mode=raw_mode,
            )
            for r in rows
        }
        bar = self._pick_by_preference(by_prov, order)
        if adjustment != "as_traded":
            inst_actions = self._resolve_actions(inst.instrument_id, providers=providers, _conn=conn)
            return adjust_bars([bar], inst_actions, adjustment=adjustment)[0]
        return bar

    def latest(
        self,
        instrument_id: str,
        *,
        providers: Sequence[str] | None = None,
        on: date | None = None,
        adjustment: str = "split",
    ) -> ResolvedBar | None:
        """Return the latest EOD bar (on or before `on`), applying `adjustment` without stitching bases."""
        if adjustment not in {"as_traded", "split", "total_return"}:
            raise ValidationError(f"Unsupported adjustment mode: {adjustment!r}")
        with closing(self._connect()) as conn:
            inst = self.get_instrument(instrument_id, _conn=conn)
            order = list(providers) if providers is not None else self.source_policy("bars", _conn=conn)
            allowed = set(order) if providers is not None else None
            return self._latest_on_conn(conn, inst, order, allowed, on, providers=providers, adjustment=adjustment)

    def latest_batch(
        self,
        instrument_ids: Sequence[str],
        *,
        providers: Sequence[str] | None = None,
        adjustment: str = "split",
    ) -> tuple[dict[str, tuple[Instrument, ResolvedBar | None]], list[str]]:
        """Fetch latest EOD bars for multiple instruments over a single SQLite connection."""
        if adjustment not in {"as_traded", "split", "total_return"}:
            raise ValidationError(f"Unsupported adjustment mode: {adjustment!r}")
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
                    found[iid] = (
                        inst,
                        self._latest_on_conn(conn, inst, order, allowed, providers=providers, adjustment=adjustment),
                    )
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

    def _latest_point(
        self, series_id: str, *, end: date | None = None, providers: Sequence[str] | None = None
    ) -> ResolvedPoint | None:
        """Newest eligible date of the alphabetically first available point field."""
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                WITH chosen AS (
                    SELECT field, MAX(trade_date) AS trade_date
                    FROM eod_points
                    WHERE series_id = :series
                      AND field IN (SELECT value FROM json_each(:fields))
                      AND (:end IS NULL OR trade_date <= :end)
                      AND (:provs IS NULL OR provider IN (SELECT value FROM json_each(:provs)))
                    GROUP BY field ORDER BY field LIMIT 1
                )
                SELECT field, trade_date, provider, value, is_final
                FROM chosen JOIN eod_points USING (trade_date, field)
                WHERE series_id = :series
                  AND (:provs IS NULL OR provider IN (SELECT value FROM json_each(:provs)))
                """,
                {
                    "series": series_id,
                    "fields": json.dumps(sorted(POINT_FIELDS)),
                    "end": end.isoformat() if end is not None else None,
                    "provs": json.dumps(list(providers)) if providers is not None else None,
                },
            ).fetchall()
            if not rows:
                return None
            order = providers if providers is not None else self.source_policy(rows[0]["field"], _conn=conn)
        row = self._pick_by_preference({r["provider"]: r for r in rows}, order)
        return ResolvedPoint(
            series_id=series_id,
            trade_date=date.fromisoformat(row["trade_date"]),
            provider=row["provider"],
            field=row["field"],
            value=row["value"],
            is_final=bool(row["is_final"]),
        )

    def latest_observation(self, ids: Sequence[str], *, provider: str | None = None) -> date | None:
        """Return the newest stored date across bars and points for any of `ids`."""
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT MAX(d) FROM (
                    SELECT MAX(trade_date) AS d FROM eod_bars
                    WHERE instrument_id IN (SELECT value FROM json_each(:ids)) AND (:prov IS NULL OR provider = :prov)
                    UNION ALL
                    SELECT MAX(trade_date) FROM eod_points
                    WHERE series_id IN (SELECT value FROM json_each(:ids)) AND (:prov IS NULL OR provider = :prov)
                )
                """,
                {"ids": json.dumps(list(ids)), "prov": provider},
            ).fetchone()
        return date.fromisoformat(row[0]) if row[0] is not None else None

    def point_series_ids(self, field: str) -> list[str]:
        """Return every stored `series_id` that carries `field`."""
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT DISTINCT series_id FROM eod_points WHERE field = ? ORDER BY series_id", (field,)
            ).fetchall()
        return [r["series_id"] for r in rows]

    def fx_book(
        self,
        *,
        pairs: Sequence[tuple[str, str]] | None = None,
        start: date | None = None,
        end: date | None = None,
        providers: Sequence[str] | None = None,
        _conn: sqlite3.Connection | None = None,
    ) -> FxBook:
        """Load stored FX observations into an `FxBook` (only series that can price `pairs`, when given)."""
        sids: str | None = None
        if pairs is not None:
            sids = json.dumps(sorted({sid for b, q in pairs for sid in candidate_series_ids(b, q)}))
        s_iso = start.isoformat() if start is not None else None
        e_iso = end.isoformat() if end is not None else None
        with self._use_conn(_conn) as conn:
            order = list(providers) if providers is not None else self.source_policy("fx_rate", _conn=conn)
            rows = conn.execute(
                """
                SELECT series_id, trade_date, provider, value, is_final
                FROM eod_points
                WHERE field = 'fx_rate'
                  AND (? IS NULL OR series_id IN (SELECT value FROM json_each(?)))
                  AND (? IS NULL OR trade_date >= ?)
                  AND (? IS NULL OR trade_date <= ?)
                """,
                (sids, sids, s_iso, s_iso, e_iso, e_iso),
            ).fetchall()
        return FxBook(
            (
                (r["series_id"], date.fromisoformat(r["trade_date"]), r["provider"], r["value"], bool(r["is_final"]))
                for r in rows
            ),
            policy=order,
            allowed=providers,
        )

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
        """Return `(units_of_quote_per_1_base, obs_date, provider)`: the last `fx_series` point on or before `on`."""
        key = (normalize_ccy(base_ccy), normalize_ccy(quote_ccy))
        return self._fx_rates([key], on, providers, max_staleness_days, _conn=_conn)[key]

    def _fx_rates(
        self,
        pairs: Sequence[tuple[str, str]],
        on: date,
        providers: Sequence[str] | None,
        max_staleness_days: int,
        *,
        _conn: sqlite3.Connection | None = None,
    ) -> dict[tuple[str, str], tuple[float, date, str] | None]:
        staleness = _validate_staleness(max_staleness_days)
        book = self.fx_book(
            pairs=pairs,
            # Legs of the oldest eligible date may themselves be carried forward.
            start=on - timedelta(days=2 * staleness),
            end=on,
            providers=providers,
            _conn=_conn,
        )
        out: dict[tuple[str, str], tuple[float, date, str] | None] = {}
        for base, quote in pairs:
            val = book.rate(base, quote, on, max_staleness_days=staleness)
            out[(base, quote)] = (val.rate, val.obs_date, val.provider) if val is not None else None
        return out

    def fx_series(
        self,
        base_ccy: str,
        quote_ccy: str,
        start: date | None = None,
        end: date | None = None,
        providers: Sequence[str] | None = None,
        *,
        max_staleness_days: int = 7,
        _conn: sqlite3.Connection | None = None,
    ) -> list[ResolvedPoint]:
        """Resolve a dated daily FX series for `base_ccy/quote_ccy` via direct, inverse, or single-hop pivot."""
        if start and end and start > end:
            raise InvalidRangeError(f"start ({start}) > end ({end})")
        staleness = _validate_staleness(max_staleness_days)
        base, quote = normalize_ccy(base_ccy), normalize_ccy(quote_ccy)
        pair_id = f"{base}/{quote}"
        if base == quote:
            ref_d = end or start
            return [ResolvedPoint(pair_id, ref_d, "identity", "fx_rate", 1.0, True)] if ref_d is not None else []
        book = self.fx_book(
            pairs=[(base, quote)],
            start=start - timedelta(days=staleness) if start is not None else None,
            end=end,
            providers=providers,
            _conn=_conn,
        )
        return [
            ResolvedPoint(pair_id, v.on, v.provider, "fx_rate", v.rate, v.is_final)
            for v in book.walk(base, quote, start=start, end=end, max_staleness_days=staleness)
        ]

    def fx_rates_batch(
        self,
        pairs: Sequence[tuple[str, str]],
        on: date,
        *,
        providers: Sequence[str] | None = None,
        max_staleness_days: int = 7,
    ) -> dict[tuple[str, str], tuple[float, date, str] | None]:
        """Resolve multiple FX pairs over a single SQLite connection."""
        requested = list(dict.fromkeys((b.strip().upper(), q.strip().upper()) for b, q in pairs))
        if not requested:
            return {}
        keys = {pair: (normalize_ccy(pair[0]), normalize_ccy(pair[1])) for pair in requested}
        resolved = self._fx_rates(list(dict.fromkeys(keys.values())), on, providers, max_staleness_days)
        return {pair: resolved[key] for pair, key in keys.items()}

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
        if not tokens or limit <= 0:
            return []

        results: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        with closing(self._connect()) as conn:
            # 1. Search instruments + identifiers without joining eod_bars (no Cartesian blowup)
            ascii_tokens = [tok for tok in tokens if tok.isascii()]
            non_ascii_tokens = [tok for tok in tokens if not tok.isascii()]
            token_specs = [
                {
                    "pat": f"%{_escape_like(tok)}%",
                    "prefixes": [
                        f"{_escape_like(pfx)}%"
                        for pfx, desc in SERIES_PREFIX_DESCRIPTIONS.items()
                        if tok in desc.lower()
                    ],
                }
                for tok in ascii_tokens
            ]
            inst_rows = conn.execute(
                """
                WITH matched AS (
                    SELECT i.instrument_id, i.kind, i.price_unit, i.currency, i.mic, i.name
                    FROM instruments i
                    WHERE (:kind IS NULL OR i.kind = :kind)
                      AND NOT EXISTS (
                          SELECT 1
                          FROM json_each(:tokens_json) tok
                          WHERE NOT (
                              LOWER(i.instrument_id) LIKE json_extract(tok.value, '$.pat') ESCAPE '\\'
                              OR LOWER(i.name) LIKE json_extract(tok.value, '$.pat') ESCAPE '\\'
                              OR LOWER(i.currency) LIKE json_extract(tok.value, '$.pat') ESCAPE '\\'
                              OR LOWER(COALESCE(i.mic, '')) LIKE json_extract(tok.value, '$.pat') ESCAPE '\\'
                              OR EXISTS (
                                  SELECT 1 FROM identifiers id
                                  WHERE id.instrument_id = i.instrument_id
                                    AND LOWER(id.scheme || ':' || id.value)
                                        LIKE json_extract(tok.value, '$.pat') ESCAPE '\\'
                              )
                              OR EXISTS (
                                  SELECT 1 FROM json_each(json_extract(tok.value, '$.prefixes')) pfx
                                  WHERE i.instrument_id LIKE pfx.value ESCAPE '\\'
                              )
                          )
                      )
                    ORDER BY i.instrument_id
                    LIMIT :lim
                )
                SELECT
                    m.instrument_id, m.kind, m.price_unit, m.currency, m.mic, m.name,
                    (SELECT GROUP_CONCAT(id.scheme || ':' || id.value, ' ')
                     FROM identifiers id WHERE id.instrument_id = m.instrument_id) AS idents,
                    (SELECT MIN(b.trade_date) FROM eod_bars b WHERE b.instrument_id = m.instrument_id) AS min_d,
                    (SELECT MAX(b.trade_date) FROM eod_bars b WHERE b.instrument_id = m.instrument_id) AS max_d
                FROM matched m
                ORDER BY m.instrument_id
                """,
                {
                    "kind": kind,
                    "tokens_json": json.dumps(token_specs),
                    "lim": -1 if non_ascii_tokens else limit,
                },
            ).fetchall()
            for r in inst_rows:
                iid = r["instrument_id"]
                desc = next((d for pfx, d in SERIES_PREFIX_DESCRIPTIONS.items() if iid.startswith(pfx)), "")
                if non_ascii_tokens:
                    hay = " ".join(
                        [iid, r["name"] or "", r["idents"] or "", r["currency"] or "", r["mic"] or "", desc]
                    ).lower()
                    if not all(tok in hay for tok in non_ascii_tokens):
                        continue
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

            # 2. Loose index scan over eod_points PK (series_id, trade_date, provider, field)
            if kind is None or kind in {"rate", "fx", "bond"}:
                pt_rows = conn.execute(
                    """
                    WITH RECURSIVE distinct_series(series_id) AS (
                        SELECT MIN(series_id) FROM eod_points
                        UNION ALL
                        SELECT (
                            SELECT MIN(series_id) FROM eod_points
                            WHERE series_id > distinct_series.series_id
                        )
                        FROM distinct_series
                        WHERE distinct_series.series_id IS NOT NULL
                    )
                    SELECT
                        s.series_id,
                        (SELECT field FROM eod_points WHERE series_id = s.series_id LIMIT 1) AS field
                    FROM distinct_series s
                    WHERE s.series_id IS NOT NULL
                    ORDER BY s.series_id
                    """
                ).fetchall()
                matched_points: list[tuple[str, str, str]] = []
                remaining = limit - len(results)
                for r in pt_rows:
                    sid = r["series_id"]
                    if sid in seen_ids:
                        continue
                    fld = r["field"]
                    desc = next((d for pfx, d in SERIES_PREFIX_DESCRIPTIONS.items() if sid.startswith(pfx)), "")
                    if not desc and fld == "fx_rate":
                        desc = f"FX Rate {sid}"
                    hay = f"{sid} {fld} {desc}".lower()
                    if all(tok in hay for tok in tokens):
                        seen_ids.add(sid)
                        matched_points.append((sid, fld, desc))
                        if len(matched_points) >= remaining:
                            break
                if matched_points:
                    bounds_rows = conn.execute(
                        """
                        SELECT
                            j.value AS series_id,
                            (SELECT MIN(trade_date) FROM eod_points WHERE series_id = j.value) AS min_d,
                            (SELECT MAX(trade_date) FROM eod_points WHERE series_id = j.value) AS max_d
                        FROM json_each(?) j
                        """,
                        (json.dumps([sid for sid, _, _ in matched_points]),),
                    ).fetchall()
                    bounds_by_sid = {r["series_id"]: (r["min_d"], r["max_d"]) for r in bounds_rows}
                    for sid, fld, desc in matched_points:
                        min_d, max_d = bounds_by_sid[sid]
                        results.append(
                            {
                                "id": sid,
                                "record_type": "point",
                                "kind": "fx" if fld == "fx_rate" else "rate",
                                "field": fld,
                                "name": desc or sid,
                                "currency": "",
                                "mic": None,
                                "min_date": min_d,
                                "max_date": max_d,
                            }
                        )
        return results
