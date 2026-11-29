"""Canonical long-format CSV market-data time-series store."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pandas as pd

from ._io import atomic_write

HISTORY_COLS = [
    "Date",
    "ISIN",
    "Ticker",
    "Bloomberg",
    "Name",
    "Asset class",
    "Currency",
    "Close local",
    "FX EUR/Local",
    "Close EUR",
    "Volume",
    "Source",
    "Price basis",
]


def read_history_df(path: str | Path) -> pd.DataFrame:
    """Return the full History table as a DataFrame (empty frame if absent)."""
    target = Path(path)
    if not target.exists():
        return pd.DataFrame(columns=HISTORY_COLS)
    df = pd.read_csv(target, float_precision="round_trip")
    if "Date" in df.columns:
        df["Date"] = pd.to_datetime(df["Date"]).dt.date
    return df


def normalize(df: pd.DataFrame) -> pd.DataFrame:
    """Canonical column order, one row per (Date, ISIN, Bloomberg, Currency) [last wins], newest first."""
    out = df.copy()
    for col in HISTORY_COLS:
        if col not in out.columns:
            out[col] = None
    out = out[HISTORY_COLS].copy()
    out["Date"] = pd.to_datetime(out["Date"]).dt.date
    out = out.drop_duplicates(subset=["Date", "ISIN", "Bloomberg", "Currency"], keep="last")
    return out.sort_values(["Date", "Bloomberg"], ascending=[False, True]).reset_index(drop=True)


def write_history_df(
    df: pd.DataFrame,
    path: str | Path,
    *,
    write_guard: Callable[[Path], None] | None = None,
) -> int:
    """Replace the whole store with normalized `df` using an atomic write."""
    target = Path(path)
    if write_guard is not None:
        write_guard(target)
    out = normalize(df)
    atomic_write(target, out.to_csv(index=False))
    return len(out)


def upsert_series(
    rows: list[dict],
    path: str | Path,
    *,
    replace_other_sources: bool = True,
    write_guard: Callable[[Path], None] | None = None,
) -> int:
    """Insert or replace store rows for the given (Date, ISIN, Bloomberg, Currency) keys.

    With ``replace_other_sources=False`` a row only fills an empty key or refreshes
    a row owned by the same ``Source``; an accepted row from a different source is kept.
    """
    target = Path(path)
    if not rows:
        return len(read_history_df(target))
    existing = read_history_df(target)
    new = pd.DataFrame(rows)
    if not replace_other_sources and len(existing):
        key = ["Date", "ISIN", "Bloomberg", "Currency"]
        held = normalize(existing.copy())
        held["Date"] = held["Date"].astype(str)
        probe = normalize(new.copy())
        probe["Date"] = probe["Date"].astype(str)
        owner = probe[key].merge(held[[*key, "Source"]], on=key, how="left")["Source"]
        keep = owner.isna() | (owner.astype(str) == probe["Source"].astype(str))
        new = probe[keep.to_numpy()]
    combined = pd.concat([existing, new], ignore_index=True)
    return write_history_df(combined, target, write_guard=write_guard)


def series_columns(series_ids: list[str], path: str | Path) -> dict[str, list[tuple]]:
    """Return ``{series_id: [(date, value), ...]}`` sorted ascending, matched on ``Bloomberg``."""
    df = read_history_df(path)
    if not len(df):
        return {}
    sub = df[df["Bloomberg"].isin(series_ids) & df["Close local"].notna()]
    return {
        str(sid): sorted(zip(g["Date"], g["Close local"].astype(float).tolist(), strict=True))
        for sid, g in sub.groupby("Bloomberg")
    }


def series_matrix(series_ids: list[str], path: str | Path) -> dict[str, dict[str, float]]:
    """Return ``{date_iso: {series_id: value}}`` matched on ``Bloomberg``."""
    df = read_history_df(path)
    if not len(df):
        return {}
    sub = df[df["Bloomberg"].isin(series_ids) & df["Close local"].notna()]
    out: dict[str, dict[str, float]] = {}
    for d, sid, val in zip(sub["Date"], sub["Bloomberg"], sub["Close local"].astype(float).tolist(), strict=True):
        out.setdefault(d.isoformat(), {})[str(sid)] = val
    return out
