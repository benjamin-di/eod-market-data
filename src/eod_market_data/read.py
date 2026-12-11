"""Zero-dependency stdlib-only read path (`ReadStore`) for live WAL and immutable snapshots."""

from __future__ import annotations

import bisect
import json
import math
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
_SAME_PROVIDER_PIVOTS: tuple[str, ...] = ("CAD", "USD", "HKD", "XDR", "EUR")
_CROSS_PROVIDER_PIVOTS: tuple[str, ...] = ("USD", "CAD", "EUR", "HKD", "XDR")


def _normalize_fx_ccy(ccy: str) -> str:
    clean = ccy.strip().upper()
    if clean == "RMB":
        return "CNY"
    return clean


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

    def _fx_direct_or_inverse_leg(
        self,
        conn: sqlite3.Connection,
        from_ccy: str,
        to_ccy: str,
        floor: date,
        on: date,
        order: Sequence[str],
        allowed: set[str] | None,
    ) -> tuple[float, date, str] | None:
        direct = self.points(
            f"{from_ccy}/{to_ccy}",
            "fx_rate",
            start=floor,
            end=on,
            providers=list(order) if allowed is not None else None,
            _conn=conn,
        )
        if direct:
            pt = direct[-1]
            if math.isfinite(pt.value) and pt.value > 0:
                return (pt.value, pt.trade_date, pt.provider)
        inverse = self.points(
            f"{to_ccy}/{from_ccy}",
            "fx_rate",
            start=floor,
            end=on,
            providers=list(order) if allowed is not None else None,
            _conn=conn,
        )
        if inverse:
            pt = inverse[-1]
            if math.isfinite(pt.value) and pt.value > 0:
                return (1.0 / pt.value, pt.trade_date, f"{pt.provider} (inverted)")
        return None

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
        """Return `(units_of_quote_per_1_base, obs_date, provider)` via direct, inverse, or single-hop pivot."""
        staleness = _validate_staleness(max_staleness_days)
        base = _normalize_fx_ccy(base_ccy)
        quote = _normalize_fx_ccy(quote_ccy)
        if base == quote:
            return (1.0, on, "identity")
        floor = on - timedelta(days=staleness)
        with self._use_conn(_conn) as conn:
            order = list(providers) if providers is not None else self.source_policy("fx_rate", _conn=conn)
            allowed = set(order) if providers is not None else None

            # 1. Direct and inverse lookup
            direct_or_inv = self._fx_direct_or_inverse_leg(conn, base, quote, floor, on, order, allowed)
            if direct_or_inv is not None:
                return direct_or_inv

            # 2. Same-provider single-hop pivot triangulation (provider policy outer, pivot inner)
            floor_iso = floor.isoformat()
            on_iso = on.isoformat()
            candidate_pivots = [p for p in _SAME_PROVIDER_PIVOTS if p != base and p != quote]
            all_sids = tuple(
                dict.fromkeys(
                    sid
                    for pivot in candidate_pivots
                    for sid in (f"{base}/{pivot}", f"{pivot}/{base}", f"{pivot}/{quote}", f"{quote}/{pivot}")
                )
            )
            if all_sids:
                placeholders = ",".join("?" for _ in all_sids)
                rows = conn.execute(
                    f"""
                    SELECT series_id, trade_date, provider, value
                    FROM eod_points
                    WHERE field = 'fx_rate'
                      AND series_id IN ({placeholders})
                      AND trade_date >= ? AND trade_date <= ?
                    ORDER BY trade_date ASC
                    """,  # noqa: S608 - parameterized placeholder count only
                    (*all_sids, floor_iso, on_iso),
                ).fetchall()
                by_prov: dict[str, dict[str, tuple[date, float]]] = {}
                for r in rows:
                    prov = r["provider"]
                    if allowed is not None and prov not in allowed:
                        continue
                    val = float(r["value"])
                    if not math.isfinite(val) or val <= 0:
                        continue
                    by_prov.setdefault(prov, {})[r["series_id"]] = (date.fromisoformat(r["trade_date"]), val)
                ordered_provs = [p for p in order if p in by_prov] + sorted(p for p in by_prov if p not in order)
                for prov in ordered_provs:
                    series_map = by_prov[prov]
                    for pivot in candidate_pivots:
                        s0, s1, s2, s3 = (
                            f"{base}/{pivot}",
                            f"{pivot}/{base}",
                            f"{pivot}/{quote}",
                            f"{quote}/{pivot}",
                        )
                        leg_a: tuple[float, date] | None = None
                        if s0 in series_map:
                            d_a, v_a = series_map[s0]
                            leg_a = (v_a, d_a)
                        elif s1 in series_map:
                            d_a, v_a = series_map[s1]
                            leg_a = (1.0 / v_a, d_a)
                        if leg_a is None:
                            continue
                        leg_b: tuple[float, date] | None = None
                        if s2 in series_map:
                            d_b, v_b = series_map[s2]
                            leg_b = (v_b, d_b)
                        elif s3 in series_map:
                            d_b, v_b = series_map[s3]
                            leg_b = (1.0 / v_b, d_b)
                        if leg_b is None:
                            continue
                        return (leg_a[0] * leg_b[0], min(leg_a[1], leg_b[1]), f"{prov} (via {pivot})")

            # 3. Cross-provider single-hop pivot triangulation
            for pivot in _CROSS_PROVIDER_PIVOTS:
                if pivot == base or pivot == quote:
                    continue
                leg_a_full = self._fx_direct_or_inverse_leg(conn, base, pivot, floor, on, order, allowed)
                if leg_a_full is None:
                    continue
                leg_b_full = self._fx_direct_or_inverse_leg(conn, pivot, quote, floor, on, order, allowed)
                if leg_b_full is None:
                    continue
                rate_a, date_a, prov_a = leg_a_full
                rate_b, date_b, prov_b = leg_b_full
                p_a = prov_a.split(" ", 1)[0]
                p_b = prov_b.split(" ", 1)[0]
                label = f"{p_a} (via {pivot})" if p_a == p_b else f"{p_a}+{p_b} (via {pivot})"
                return (rate_a * rate_b, min(date_a, date_b), label)
        return None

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
        base = _normalize_fx_ccy(base_ccy)
        quote = _normalize_fx_ccy(quote_ccy)
        pair_id = f"{base}/{quote}"
        if base == quote:
            ref_d = end or start
            if ref_d is None:
                return []
            return [ResolvedPoint(pair_id, ref_d, "identity", "fx_rate", 1.0, True)]

        candidate_sids: set[str] = {f"{base}/{quote}", f"{quote}/{base}"}
        pivots = tuple(p for p in _SAME_PROVIDER_PIVOTS if p != base and p != quote)
        for pivot in pivots:
            candidate_sids.update((f"{base}/{pivot}", f"{pivot}/{base}", f"{pivot}/{quote}", f"{quote}/{pivot}"))

        q_start = (start - timedelta(days=staleness)).isoformat() if start is not None else None
        q_end = end.isoformat() if end is not None else None
        with self._use_conn(_conn) as conn:
            order = list(providers) if providers is not None else self.source_policy("fx_rate", _conn=conn)
            allowed = set(order) if providers is not None else None
            rows = conn.execute(
                """
                SELECT series_id, trade_date, provider, value
                FROM eod_points
                WHERE field = 'fx_rate'
                  AND series_id IN (SELECT value FROM json_each(?))
                  AND (? IS NULL OR trade_date >= ?)
                  AND (? IS NULL OR trade_date <= ?)
                ORDER BY trade_date ASC, provider ASC
                """,
                (json.dumps(sorted(candidate_sids)), q_start, q_start, q_end, q_end),
            ).fetchall()
        if not rows:
            return []

        exact_by_sid_date: dict[tuple[str, date], dict[str, float]] = {}
        series_prov_dates: dict[tuple[str, str], list[date]] = {}
        series_prov_vals: dict[tuple[str, str], list[float]] = {}
        all_provs: set[str] = set()
        candidate_dates: set[date] = set()

        for r in rows:
            prov = r["provider"]
            if allowed is not None and prov not in allowed:
                continue
            val = float(r["value"])
            if not math.isfinite(val) or val <= 0:
                continue
            sid = r["series_id"]
            d = date.fromisoformat(r["trade_date"])
            all_provs.add(prov)
            exact_by_sid_date.setdefault((sid, d), {})[prov] = val
            sp = (sid, prov)
            series_prov_dates.setdefault(sp, []).append(d)
            series_prov_vals.setdefault(sp, []).append(val)
            if (start is None or d >= start) and (end is None or d <= end):
                candidate_dates.add(d)

        if not candidate_dates:
            return []

        ordered_provs = [p for p in order if p in all_provs] + sorted(p for p in all_provs if p not in order)

        def _latest_for_sid_prov(sid: str, prov: str, floor_d: date, on_d: date) -> tuple[date, float] | None:
            dates_list = series_prov_dates.get((sid, prov))
            if not dates_list:
                return None
            idx = bisect.bisect_right(dates_list, on_d) - 1
            if idx < 0:
                return None
            found_d = dates_list[idx]
            if found_d < floor_d:
                return None
            return (found_d, series_prov_vals[(sid, prov)][idx])

        def _best_leg(from_c: str, to_c: str, floor_d: date, on_d: date) -> tuple[float, date, str] | None:
            for sid, inv in ((f"{from_c}/{to_c}", False), (f"{to_c}/{from_c}", True)):
                best_d: date | None = None
                by_p: dict[str, float] = {}
                for prov in ordered_provs:
                    hit = _latest_for_sid_prov(sid, prov, floor_d, on_d)
                    if hit is None:
                        continue
                    hd, hv = hit
                    if best_d is None or hd > best_d:
                        best_d = hd
                        by_p = {prov: hv}
                    elif hd == best_d:
                        by_p[prov] = hv
                if best_d is not None and by_p:
                    chosen_p = next(p for p in ordered_provs if p in by_p)
                    val = by_p[chosen_p]
                    return (1.0 / val, best_d, f"{chosen_p} (inverted)") if inv else (val, best_d, chosen_p)
            return None

        resolved: list[ResolvedPoint] = []
        for d in sorted(candidate_dates):
            floor_d = d - timedelta(days=staleness)
            # 1. Exact-date direct
            direct_map = exact_by_sid_date.get((f"{base}/{quote}", d))
            if direct_map:
                prov = next(p for p in ordered_provs if p in direct_map)
                resolved.append(ResolvedPoint(pair_id, d, prov, "fx_rate", direct_map[prov], True))
                continue
            # 2. Exact-date inverse
            inv_map = exact_by_sid_date.get((f"{quote}/{base}", d))
            if inv_map:
                prov = next(p for p in ordered_provs if p in inv_map)
                resolved.append(ResolvedPoint(pair_id, d, f"{prov} (inverted)", "fx_rate", 1.0 / inv_map[prov], True))
                continue
            # 3. Same-provider pivot (provider policy outer, pivot inner; at least one leg updated on d)
            hit_pt: ResolvedPoint | None = None
            for prov in ordered_provs:
                for pivot in _SAME_PROVIDER_PIVOTS:
                    if pivot == base or pivot == quote:
                        continue
                    la = _latest_for_sid_prov(f"{base}/{pivot}", prov, floor_d, d)
                    la_inv = False
                    if la is None:
                        la = _latest_for_sid_prov(f"{pivot}/{base}", prov, floor_d, d)
                        la_inv = True
                    if la is None:
                        continue
                    lb = _latest_for_sid_prov(f"{pivot}/{quote}", prov, floor_d, d)
                    lb_inv = False
                    if lb is None:
                        lb = _latest_for_sid_prov(f"{quote}/{pivot}", prov, floor_d, d)
                        lb_inv = True
                    if lb is None:
                        continue
                    if max(la[0], lb[0]) != d:
                        continue
                    ra = (1.0 / la[1]) if la_inv else la[1]
                    rb = (1.0 / lb[1]) if lb_inv else lb[1]
                    hit_pt = ResolvedPoint(pair_id, d, f"{prov} (via {pivot})", "fx_rate", ra * rb, True)
                    break
                if hit_pt is not None:
                    break
            if hit_pt is not None:
                resolved.append(hit_pt)
                continue
            # 4. Cross-provider pivot (at least one leg updated on d)
            for pivot in _CROSS_PROVIDER_PIVOTS:
                if pivot == base or pivot == quote:
                    continue
                leg_a_full = _best_leg(base, pivot, floor_d, d)
                if leg_a_full is None:
                    continue
                leg_b_full = _best_leg(pivot, quote, floor_d, d)
                if leg_b_full is None:
                    continue
                ra, da, pa = leg_a_full
                rb, db, pb = leg_b_full
                if max(da, db) != d:
                    continue
                p_a = pa.split(" ", 1)[0]
                p_b = pb.split(" ", 1)[0]
                label = f"{p_a} (via {pivot})" if p_a == p_b else f"{p_a}+{p_b} (via {pivot})"
                resolved.append(ResolvedPoint(pair_id, d, label, "fx_rate", ra * rb, True))
                break
        return resolved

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
