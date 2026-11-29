"""Command-line interface for eod-market-data."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, date, datetime
from pathlib import Path

from . import calendar, fx_backfill, store
from .providers import treasury, twelvedata


def _cmd_inspect(args: argparse.Namespace) -> int:
    df = store.read_history_df(args.store)
    if not len(df):
        print(json.dumps({"rows": 0, "series": 0, "min_date": None, "max_date": None}, indent=2))
        return 0
    summary = {
        "rows": len(df),
        "series": int(df["Bloomberg"].nunique()),
        "asset_classes": sorted(df["Asset class"].dropna().astype(str).unique().tolist()),
        "min_date": str(df["Date"].min()),
        "max_date": str(df["Date"].max()),
    }
    print(json.dumps(summary, indent=2))
    return 0


def _cmd_treasury(args: argparse.Namespace) -> int:
    asof = date.fromisoformat(args.as_of) if args.as_of else None
    curve, curve_date = treasury.treasury_by_label(asof)
    print(json.dumps({"date": str(curve_date), "yields": curve}, indent=2))
    return 0


def _cmd_gold_spot(args: argparse.Namespace) -> int:
    now = datetime.now(UTC)
    asof = date.fromisoformat(args.as_of) if args.as_of else calendar.completed_reporting_day(now)
    rows = twelvedata.gold_spot_rows(asof, now)
    if args.store:
        total = store.upsert_series(rows, args.store)
        print(json.dumps({"written_rows": len(rows), "store_rows": total}, indent=2))
    else:
        print(json.dumps([{"Date": str(r["Date"]), "Close local": r["Close local"]} for r in rows], indent=2))
    return 0


def _cmd_backfill_fx(args: argparse.Namespace) -> int:
    audit = fx_backfill.prepare(
        args.source,
        args.currency,
        date.fromisoformat(args.start),
        date.fromisoformat(args.end),
        args.out,
        base_currency=args.base_currency,
    )
    print(json.dumps({"added_rows": audit["added_rows"], "candidate": audit["candidate"]}, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="eod-data", description="Canonical EOD market-data CLI.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_ins = sub.add_parser("inspect", help="Summarize rows, series, and date range in a CSV store.")
    p_ins.add_argument("--store", type=Path, required=True, help="Path to market-data-history.csv.")
    p_ins.set_defaults(func=_cmd_inspect)

    p_tr = sub.add_parser("treasury", help="Fetch the latest US Treasury daily par-yield curve.")
    p_tr.add_argument("--as-of", default=None, help="Upper date bound YYYY-MM-DD.")
    p_tr.set_defaults(func=_cmd_treasury)

    p_gold = sub.add_parser("gold-spot", help="Fetch 17:00 America/New_York XAU/USD spot closes (Twelve Data).")
    p_gold.add_argument("--store", type=Path, default=None, help="Optional CSV store path to upsert into.")
    p_gold.add_argument("--as-of", default=None, help="Reporting date YYYY-MM-DD.")
    p_gold.set_defaults(func=_cmd_gold_spot)

    p_fx = sub.add_parser("backfill-fx", help="Prepare an append-only FX backfill CSV.")
    p_fx.add_argument("--source", type=Path, required=True, help="Existing market-data-history.csv.")
    p_fx.add_argument("--out", type=Path, required=True, help="New candidate CSV output path.")
    p_fx.add_argument("--currency", action="append", required=True, help="Non-base ISO currency code (repeatable).")
    p_fx.add_argument("--start", required=True, help="Start date YYYY-MM-DD.")
    p_fx.add_argument("--end", required=True, help="End date YYYY-MM-DD.")
    p_fx.add_argument("--base-currency", default="EUR", help="Base currency code (default: EUR).")
    p_fx.set_defaults(func=_cmd_backfill_fx)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
