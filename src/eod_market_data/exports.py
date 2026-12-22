"""Atomic read-only JSON FX exports (`fx-rates.json` + `fx-history.json`) over ReadStore (stdlib only)."""

from __future__ import annotations

import json
import math
import os
import re
import stat
import tempfile
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from .read import ReadStore, _validate_staleness

_PAIR_RE = re.compile(r"[A-Z]{3}/[A-Z]{3}")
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

    book = store.fx_book()
    currencies = {ccy for sid in book.series_ids() if _PAIR_RE.fullmatch(sid) for ccy in sid.split("/") if ccy != "EUR"}

    history_rows: list[tuple[date, str, float, str]] = []
    latest_by_ccy: dict[str, tuple[date, float]] = {}
    for ccy in sorted(currencies):
        # Only dates on which `ccy` itself was published: consumers apply their own carry-forward limit.
        own_dates = book.observation_dates(sid for sid in book.series_ids() if ccy in sid.split("/"))
        for val in book.walk("EUR", ccy, max_staleness_days=staleness):
            if val.on not in own_dates:
                continue
            history_rows.append((val.on, ccy, val.rate, val.provider))
            latest_by_ccy[ccy] = (val.on, val.rate)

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
