"""Append-only FX history backfill using Twelve Data primary and yfinance fallback."""

from __future__ import annotations

import contextlib
import csv
import io
import json
import math
import re
from datetime import date
from pathlib import Path

from ._io import atomic_write, digest
from .providers import twelvedata
from .providers import yfinance as yf_provider
from .store import HISTORY_COLS

KEY_FIELDS = ("Date", "ISIN", "Bloomberg", "Currency")


def key(row: dict) -> tuple[str, ...]:
    return tuple(str(row.get(field, "")) for field in KEY_FIELDS)


def append_missing(existing: list[dict], additions: list[dict]) -> tuple[list[dict], list[dict]]:
    """Append new FX observations without modifying any existing row."""
    result = [dict(row) for row in existing]
    seen = {key(row) for row in result}
    if len(seen) != len(result):
        raise ValueError("Duplicate keys in accepted history; repair separately")
    inserted: list[dict] = []
    for row in additions:
        value = float(row["Close local"])
        if row["Asset class"] != "FX" or not math.isfinite(value) or value <= 0:
            raise ValueError("Invalid FX observation")
        if key(row) not in seen:
            result.append(dict(row))
            inserted.append(dict(row))
            seen.add(key(row))
    return result, inserted


def prepare(
    source: str | Path,
    currencies: list[str],
    start: date,
    end: date,
    output: str | Path,
    *,
    base_currency: str = "EUR",
) -> dict:
    """Prepare a candidate CSV with missing FX observations appended (existing rows byte-preserved)."""
    base_ccy = str(base_currency).upper()
    if not re.fullmatch(r"[A-Z]{3}", base_ccy):
        raise ValueError("base_currency must be a three-letter ISO currency code")
    if start > end:
        raise ValueError("Start must be on or before end")
    if not currencies:
        raise ValueError("At least one target currency is required")
    if any(not re.fullmatch(r"[A-Z]{3}", c) or c == base_ccy for c in currencies):
        raise ValueError(f"Use non-{base_ccy} three-letter currency codes")
    source_path = Path(source).resolve()
    output_path = Path(output).resolve()
    audit_path = output_path.with_suffix(".audit.json").resolve()
    if output_path == source_path or output_path.exists():
        raise ValueError("Choose a new candidate path; never replace accepted/evidence files")
    if output_path.name.endswith(".audit.json") or audit_path in (output_path, source_path) or audit_path.exists():
        raise ValueError("Candidate audit path collides with an existing or target file")
    with source_path.open(newline="") as handle:
        reader = csv.DictReader(handle)
        fields = reader.fieldnames
        existing = list(reader)
    if fields != HISTORY_COLS:
        raise ValueError("Source CSV schema does not match HISTORY_COLS")
    additions: list[dict] = []
    for ccy in sorted(set(currencies)):
        pair = f"{base_ccy}{ccy}=X"
        captured = io.StringIO()
        with contextlib.redirect_stdout(captured), contextlib.redirect_stderr(captured):
            values = twelvedata.fetch_twelvedata_fx(pair, start, end)
            provider = f"Twelve Data ({base_ccy}/{ccy})"
            if not len(values):
                values = yf_provider.fetch_fx(pair, start, end)
                provider = f"yfinance ({pair})"
        if not len(values):
            raise RuntimeError(f"No FX observations returned for {pair}; nothing written")
        for day, value in values.items():
            if not start <= day <= end:
                raise ValueError("Provider returned a date outside requested window")
            row = dict.fromkeys(fields, "")
            row.update(
                Date=day.isoformat(),
                ISIN=f"FX:{pair}",
                Ticker=pair,
                Bloomberg=pair,
                Name=f"FX {pair}",
                Currency=ccy,
                **{
                    "Asset class": "FX",
                    "Close local": str(float(value)),
                    "Volume": "0.0",
                    "Source": provider,
                },
            )
            additions.append(row)
    merged, inserted = append_missing(existing, additions)
    original = {key(r): r for r in existing}
    if not all(r == original[key(r)] for r in merged if key(r) in original):
        raise RuntimeError("Existing market-data rows were modified during FX backfill")
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fields, lineterminator="\n")
    writer.writeheader()
    writer.writerows(merged)
    atomic_write(output_path, buf.getvalue())
    audit = dict(
        base_market_data=str(source_path),
        base_market_sha256=digest(source_path),
        base_currency=base_ccy,
        requested_start=str(start),
        requested_end=str(end),
        currencies=sorted(set(currencies)),
        existing_rows=len(existing),
        added_rows=len(inserted),
        existing_rows_changed=0,
        candidate=str(output_path),
        candidate_sha256=digest(output_path),
        observations=inserted,
    )
    atomic_write(audit_path, json.dumps(audit, indent=2) + "\n")
    return audit
