"""Atomic read-only JSON FX exports (`fx-rates.json` + `fx-history.json`) over ReadStore (stdlib only)."""

from __future__ import annotations

import bisect
import json
import math
import os
import stat
import tempfile
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from .read import _CROSS_PROVIDER_PIVOTS, _SAME_PROVIDER_PIVOTS, ReadStore, _validate_staleness

_INV_QUANT = Decimal("0.000000000001")  # 12 decimal places for EUR-per-unit reciprocals


def _decimal_str(val: float) -> str:
    """Format a finite positive float as a plain Decimal string (no scientific notation)."""
    if not math.isfinite(val) or val <= 0:
        raise ValueError(f"FX rate must be finite and positive, got {val!r}")
    return format(Decimal(str(val)).normalize(), "f")


def _decimal_inv_str(val: float) -> str:
    """Format `1 / val` as a plain Decimal string with up to 12 decimal places."""
    if not math.isfinite(val) or val <= 0:
        raise ValueError(f"FX rate must be finite and positive, got {val!r}")
    inv = (Decimal(1) / Decimal(str(val))).quantize(_INV_QUANT)
    if inv <= 0:
        inv = Decimal(1) / Decimal(str(val))
    return format(inv.normalize(), "f")


def _ensure_public_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if stat.S_IMODE(path.stat().st_mode) != 0o755:
        try:
            os.chmod(path, 0o755)  # noqa: S103 - intentional world-readable :ro export dir
        except PermissionError:
            pass


def _atomic_write_public(path: Path, payload: bytes) -> None:
    """Atomically write a world-readable (`0644`) file into a `0755` directory."""
    _ensure_public_dir(path.parent)
    temp: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            temp = Path(handle.name)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp, 0o644)
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def export_fx_files(
    store: ReadStore,
    export_dir: str | Path,
    *,
    max_staleness_days: int = 7,
) -> dict[str, Any]:
    """Atomically export `fx-rates.json` (`fx-rates/1`) and `fx-history.json` (`fx-history/1`) to `export_dir`."""
    staleness = _validate_staleness(max_staleness_days)
    out_dir = Path(export_dir)
    _ensure_public_dir(out_dir)

    with closing(store._connect()) as conn:
        order = store.source_policy("fx_rate", _conn=conn)
        rows = conn.execute(
            """
            SELECT series_id, trade_date, provider, value
            FROM eod_points
            WHERE field = 'fx_rate'
            ORDER BY trade_date ASC, provider ASC
            """
        ).fetchall()

    exact_by_sid_date: dict[tuple[str, date], dict[str, float]] = {}
    series_prov_dates: dict[tuple[str, str], list[date]] = {}
    series_prov_vals: dict[tuple[str, str], list[float]] = {}
    dates_by_ccy: dict[str, set[date]] = {}
    all_provs: set[str] = set()

    for r in rows:
        sid = str(r["series_id"]).strip().upper()
        if "/" not in sid or len(sid) != 7:
            continue
        c1, c2 = sid[:3], sid[4:]
        if not (c1.isalpha() and c2.isalpha()) or c1 == c2:
            continue
        val = float(r["value"])
        if not math.isfinite(val) or val <= 0:
            continue
        prov = str(r["provider"])
        d = date.fromisoformat(str(r["trade_date"])[:10])
        all_provs.add(prov)
        exact_by_sid_date.setdefault((sid, d), {})[prov] = val
        sp = (sid, prov)
        series_prov_dates.setdefault(sp, []).append(d)
        series_prov_vals.setdefault(sp, []).append(val)
        if c1 != "EUR":
            dates_by_ccy.setdefault(c1, set()).add(d)
        if c2 != "EUR":
            dates_by_ccy.setdefault(c2, set()).add(d)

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

    def _resolve_eur_to(ccy: str, d: date) -> tuple[float, str] | None:
        floor_d = d - timedelta(days=staleness)
        # 1. Exact-date direct EUR/ccy
        direct_map = exact_by_sid_date.get((f"EUR/{ccy}", d))
        if direct_map:
            prov = next(p for p in ordered_provs if p in direct_map)
            return (direct_map[prov], prov)
        # 2. Exact-date inverse ccy/EUR
        inv_map = exact_by_sid_date.get((f"{ccy}/EUR", d))
        if inv_map:
            prov = next(p for p in ordered_provs if p in inv_map)
            return (1.0 / inv_map[prov], f"{prov} (inverted)")
        # 3. Same-provider single-hop pivot (provider policy outer, pivot inner)
        for prov in ordered_provs:
            for pivot in _SAME_PROVIDER_PIVOTS:
                if pivot == "EUR" or pivot == ccy:
                    continue
                la = _latest_for_sid_prov(f"EUR/{pivot}", prov, floor_d, d)
                la_inv = False
                if la is None:
                    la = _latest_for_sid_prov(f"{pivot}/EUR", prov, floor_d, d)
                    la_inv = True
                if la is None:
                    continue
                lb = _latest_for_sid_prov(f"{pivot}/{ccy}", prov, floor_d, d)
                lb_inv = False
                if lb is None:
                    lb = _latest_for_sid_prov(f"{ccy}/{pivot}", prov, floor_d, d)
                    lb_inv = True
                if lb is None:
                    continue
                if max(la[0], lb[0]) != d:
                    continue
                ra = (1.0 / la[1]) if la_inv else la[1]
                rb = (1.0 / lb[1]) if lb_inv else lb[1]
                rate = ra * rb
                if math.isfinite(rate) and rate > 0:
                    return (rate, f"{prov} (via {pivot})")
        # 4. Cross-provider single-hop pivot
        for pivot in _CROSS_PROVIDER_PIVOTS:
            if pivot == "EUR" or pivot == ccy:
                continue
            leg_a = _best_leg("EUR", pivot, floor_d, d)
            if leg_a is None:
                continue
            leg_b = _best_leg(pivot, ccy, floor_d, d)
            if leg_b is None:
                continue
            ra, da, pa = leg_a
            rb, db, pb = leg_b
            if max(da, db) != d:
                continue
            rate = ra * rb
            if not math.isfinite(rate) or rate <= 0:
                continue
            p_a = pa.split(" ", 1)[0]
            p_b = pb.split(" ", 1)[0]
            label = f"{p_a} (via {pivot})" if p_a == p_b else f"{p_a}+{p_b} (via {pivot})"
            return (rate, label)
        return None

    history_rows: list[tuple[date, str, float, str]] = []
    latest_by_ccy: dict[str, tuple[date, float]] = {}

    for ccy in sorted(dates_by_ccy):
        for d in sorted(dates_by_ccy[ccy]):
            resolved = _resolve_eur_to(ccy, d)
            if resolved is None:
                continue
            rate, prov = resolved
            if not math.isfinite(rate) or rate <= 0:
                continue
            history_rows.append((d, ccy, rate, prov))
            prev = latest_by_ccy.get(ccy)
            if prev is None or d >= prev[0]:
                latest_by_ccy[ccy] = (d, rate)

    history_rows.sort(key=lambda item: (item[0], item[1]))

    as_of = max((d for d, _ in latest_by_ccy.values()), default=None)
    rates_doc: dict[str, Any] = {
        "schema": "fx-rates/1",
        "base": "EUR",
        "as_of": as_of.isoformat() if as_of is not None else None,
        "rates": {
            ccy: {"rate": _decimal_str(rate), "date": d.isoformat()} for ccy, (d, rate) in sorted(latest_by_ccy.items())
        },
    }
    exported_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    history_doc: dict[str, Any] = {
        "schema": "fx-history/1",
        "base": "EUR",
        "exported_at": exported_at,
        "rates": [
            {
                "date": d.isoformat(),
                "currency": ccy,
                "eur_per": _decimal_inv_str(rate),
                "provider": prov,
            }
            for d, ccy, rate, prov in history_rows
        ],
    }

    rates_path = out_dir / "fx-rates.json"
    history_path = out_dir / "fx-history.json"
    _atomic_write_public(rates_path, (json.dumps(rates_doc, indent=2, allow_nan=False) + "\n").encode("utf-8"))
    _atomic_write_public(history_path, (json.dumps(history_doc, indent=2, allow_nan=False) + "\n").encode("utf-8"))
    return {
        "export_dir": str(out_dir),
        "currencies": len(latest_by_ccy),
        "history_rows": len(history_rows),
        "as_of": rates_doc["as_of"],
    }
