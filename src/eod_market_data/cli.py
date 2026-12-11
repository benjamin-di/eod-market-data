"""Unified zero-dependency CLI for eod-market-data (init/sync/check/inspect/export/import/snapshot)."""

from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from .calendars import default_calendar
from .config import load_config
from .db import MarketDB
from .exporters import export_csv, export_json
from .legacy_csv import export_legacy_csv, import_legacy_csv
from .models import Batch, Identifier, MarketDataError
from .quality import check_db
from .read import ReadStore
from .service import QueryService
from .sources import (
    AixSource,
    AlphaVantageSource,
    AsxSource,
    AthexSource,
    B3CotahistSource,
    BankOfCanadaSource,
    BisFxSource,
    BoerseFrankfurtSource,
    BoeYieldCurveSource,
    CboeIndexSource,
    CentralBankSeriesSource,
    CmeTermSofrSource,
    DtccSdrSwapsSource,
    EcbExrSource,
    EiaSpotSource,
    EuronextSource,
    HkexFuturesSource,
    HkexSource,
    HkmaSource,
    ImfFxSource,
    IndiaUdiffSource,
    LseSource,
    MofJgbSource,
    NasdaqSource,
    NyFedRatesSource,
    RiksbankSwestrSource,
    SgxSource,
    ShfeIneFuturesSource,
    TaifexSource,
    TmxSource,
    TreasurySource,
    TwelveDataEquitySource,
    TwelveDataFxSource,
    TwelveDataSpotSource,
    TwseSource,
    WorldBankCommoditySource,
    ZceFuturesSource,
    plan_tasks,
)
from .symbology import DEFAULT_FX_SOURCE_POLICY, macro_preset_candidates, resolve, targets_from_instruments


def _builtin_source(name: str, calendar: Any) -> Any:
    if name == "lse":
        return LseSource(calendar=calendar)
    if name == "euronext":
        return EuronextSource(calendar=calendar)
    if name == "boerse_frankfurt":
        return BoerseFrankfurtSource(calendar=calendar)
    if name == "hkex":
        return HkexSource(calendar=calendar)
    if name == "hkex_futures":
        return HkexFuturesSource()
    if name == "nasdaq":
        return NasdaqSource(calendar=calendar)
    if name == "treasury":
        return TreasurySource(mode="par")
    if name == "treasury_real":
        return TreasurySource(mode="real")
    if name == "treasury_bills":
        return TreasurySource(mode="bills")
    if name == "nyfed":
        return NyFedRatesSource()
    if name == "dtcc_sdr":
        return DtccSdrSwapsSource()
    if name == "cme_sofr":
        return CmeTermSofrSource()
    if name == "boe_ois":
        return BoeYieldCurveSource(mode="ois")
    if name == "boe_gilts":
        return BoeYieldCurveSource(mode="nominal")
    if name == "boe_gilts_real":
        return BoeYieldCurveSource(mode="real")
    if name == "mof_jgb":
        return MofJgbSource()
    if name == "hkma_hibor":
        return HkmaSource(mode="hibor")
    if name == "hkma_fx":
        return HkmaSource(mode="fx")
    if name == "swestr":
        return RiksbankSwestrSource()
    if name == "imf_fx":
        return ImfFxSource()
    if name == "boc":
        return BankOfCanadaSource(mode="fx")
    if name == "boc_yields":
        return BankOfCanadaSource(mode="yields")
    if name == "boc_bcpi":
        return BankOfCanadaSource(mode="bcpi")
    if name == "eia_spot":
        return EiaSpotSource()
    if name in {"shfe", "ine"}:
        return ShfeIneFuturesSource(venue=name)
    if name == "zce":
        return ZceFuturesSource()
    if name == "worldbank_cmo":
        return WorldBankCommoditySource()
    if name == "cboe":
        return CboeIndexSource()
    if name in {"nse_cm", "bse_cm", "nse_fo"}:
        return IndiaUdiffSource(venue=name)
    if name == "b3":
        return B3CotahistSource()
    if name == "twse":
        return TwseSource()
    if name == "taifex":
        return TaifexSource()
    if name == "tmx":
        return TmxSource(calendar=calendar)
    if name == "sgx":
        return SgxSource()
    if name == "asx":
        return AsxSource()
    if name == "athex":
        return AthexSource()
    if name == "aix":
        return AixSource()
    if name == "alphavantage":
        return AlphaVantageSource()
    if name == "twelvedata":
        return TwelveDataFxSource()
    if name == "twelvedata_equity":
        return TwelveDataEquitySource()
    if name == "twelvedata_spot":
        return TwelveDataSpotSource()
    if name == "ecb":
        return EcbExrSource()
    if name == "bis":
        return BisFxSource()
    if name == "centralbank":
        return CentralBankSeriesSource()
    if name == "yfinance":
        from .sources.yfinance import YFinanceSource

        return YFinanceSource(calendar=calendar)
    raise MarketDataError(f"Unknown built-in source: {name!r}", code="unknown_source")


def _cmd_init(args: argparse.Namespace) -> int:
    db = MarketDB(args.db)
    if args.config:
        cfg = load_config(args.config)
        for scope, provs in cfg.source_policies.items():
            db.set_source_policy(scope, provs)
        res = db.ingest(Batch(source="init", instruments=cfg.instruments, identifiers=cfg.identifiers))
        print(
            json.dumps(
                {
                    "db": str(db.path),
                    "instruments": res.instruments_upserted,
                    "identifiers": res.identifiers_upserted,
                    "policies": sorted(cfg.source_policies),
                },
                indent=2,
            )
        )
    elif args.preset == "macro":
        cands = macro_preset_candidates()
        db.ensure_source_policy("fx_rate", DEFAULT_FX_SOURCE_POLICY)
        res = db.ingest(Batch(source="init-preset-macro", instruments=tuple(c.to_instrument() for c in cands)))
        print(
            json.dumps(
                {
                    "db": str(db.path),
                    "preset": "macro",
                    "instruments": res.instruments_upserted,
                },
                indent=2,
            )
        )
    else:
        print(json.dumps({"db": str(db.path), "initialized": True}, indent=2))
    return 0


def _cmd_inspect(args: argparse.Namespace) -> int:
    target = Path(args.store)
    if target.suffix.lower() == ".csv":
        from . import store as legacy_store

        df = legacy_store.read_history_df(target)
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
    ro = ReadStore.open_snapshot(target) if args.snapshot else ReadStore.open(target)
    print(json.dumps(ro.summary(), indent=2))
    return 0


def _cmd_sync(args: argparse.Namespace) -> int:
    db = MarketDB(args.db)
    if args.config:
        cfg = load_config(args.config)
        for scope, provs in cfg.source_policies.items():
            db.set_source_policy(scope, provs)
        db.ingest(Batch(source="sync-meta", instruments=cfg.instruments, identifiers=cfg.identifiers))
        targets_by_source = cfg.targets_by_source
    else:
        ro_meta = ReadStore.open(args.db)
        targets_by_source = targets_from_instruments(ro_meta.list_instruments())

    cal = default_calendar()
    now_utc = datetime.now(UTC)
    end_d = date.fromisoformat(args.end) if args.end else now_utc.date()
    start_d = date.fromisoformat(args.start) if args.start else (end_d - timedelta(days=args.lookback_days))
    selected = set(args.source) if args.source else set(targets_by_source)
    ro = ReadStore.open(args.db)

    planned: list[tuple[str, Any, list[Any]]] = []
    for src_name in sorted(selected):
        targets = targets_by_source.get(src_name, ())
        if not targets:
            continue
        source = _builtin_source(src_name, cal)
        tasks = plan_tasks(source, targets, start=start_d, end=end_d, store=ro, calendar=cal, now=now_utc)
        planned.append((src_name, source, tasks))

    report: dict[str, Any] = {"db": str(db.path), "start": start_d.isoformat(), "end": end_d.isoformat(), "sources": {}}
    if args.dry_run:
        for src_name, _source, tasks in planned:
            report["sources"][src_name] = {
                "tasks": len(tasks),
                "bars_upserted": 0,
                "points_upserted": 0,
                "dry_run": True,
            }
        print(json.dumps(report, indent=2))
        return 0

    def _fetch_source(source: Any, tasks: list[Any]) -> list[Any]:
        return [source.fetch(task) for task in tasks]

    runnable = [(src_name, source, tasks) for src_name, source, tasks in planned if tasks]
    for src_name, _source, tasks in planned:
        if not tasks:
            report["sources"][src_name] = {
                "tasks": 0,
                "bars_upserted": 0,
                "points_upserted": 0,
                "dry_run": False,
            }

    max_workers = args.workers if args.workers > 0 else min(6, max(1, len(runnable)))
    fetched_batches: dict[str, tuple[int, list[Any]]] = {}
    if max_workers <= 1 or len(runnable) <= 1:
        for src_name, source, tasks in runnable:
            fetched_batches[src_name] = (len(tasks), _fetch_source(source, tasks))
    else:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            future_map = {
                pool.submit(_fetch_source, source, tasks): (src_name, len(tasks))
                for src_name, source, tasks in runnable
            }
            for fut in as_completed(future_map):
                src_name, n_tasks = future_map[fut]
                fetched_batches[src_name] = (n_tasks, fut.result())

    for src_name in sorted(fetched_batches):
        n_tasks, batches = fetched_batches[src_name]
        bars_n = 0
        points_n = 0
        for batch in batches:
            res = db.ingest(batch)
            bars_n += res.bars_upserted
            points_n += res.points_upserted
        report["sources"][src_name] = {
            "tasks": n_tasks,
            "bars_upserted": bars_n,
            "points_upserted": points_n,
            "dry_run": False,
        }
    print(json.dumps(report, indent=2))
    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    ro = ReadStore.open_snapshot(args.db) if args.snapshot else ReadStore.open(args.db)
    as_of = date.fromisoformat(args.as_of) if args.as_of else None
    cal = default_calendar()
    report = check_db(
        ro,
        calendar=cal,
        as_of=as_of,
        jump_threshold=args.jump_threshold,
        divergence_threshold=args.divergence_threshold,
        base_currency=args.base_currency,
    )
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 2


def _cmd_export(args: argparse.Namespace) -> int:
    ro = ReadStore.open_snapshot(args.db) if args.snapshot else ReadStore.open(args.db)
    fmt = args.format or (Path(args.out).suffix.lstrip(".").lower() or "csv")
    if fmt == "legacy-csv":
        n = export_legacy_csv(ro, args.out, base_currency=args.base_currency)
    elif fmt == "json":
        n = export_json(ro, args.out, adjustment=args.adjustment)
    else:
        n = export_csv(ro, args.out, adjustment=args.adjustment)
    print(json.dumps({"exported_rows": n, "format": fmt, "out": str(args.out)}, indent=2))
    return 0


def _cmd_import(args: argparse.Namespace) -> int:
    db = MarketDB(args.db)
    res = import_legacy_csv(db, args.source)
    print(
        json.dumps(
            {
                "run_id": res.run_id,
                "instruments": res.instruments_upserted,
                "bars": res.bars_upserted,
                "points": res.points_upserted,
                "actions": res.actions_upserted,
            },
            indent=2,
        )
    )
    return 0


def _cmd_snapshot(args: argparse.Namespace) -> int:
    db = MarketDB(args.db)
    snap = db.export_snapshot(args.out, overwrite=args.overwrite)
    print(json.dumps({"snapshot": str(snap)}, indent=2))
    return 0


def _ingest_candidate(db: MarketDB, cand: Any, *, sync_now: bool, lookback_days: int = 14) -> dict[str, Any]:
    idents = [Identifier(cand.instrument_id, "isin", cand.isin)] if cand.isin else []
    db.ingest(Batch(source="track", instruments=(cand.to_instrument(),), identifiers=tuple(idents)))
    out: dict[str, Any] = {"tracked": cand.to_dict(), "synced": False}
    if sync_now and cand.fetchable_by:
        cal = default_calendar()
        now_utc = datetime.now(UTC)
        end_d = now_utc.date()
        start_d = end_d - timedelta(days=lookback_days)
        ro = ReadStore.open(db.path)
        tmap = targets_from_instruments([cand.to_instrument()])
        bars_n = 0
        pts_n = 0
        for src_name, targets in tmap.items():
            src = _builtin_source(src_name, cal)
            for task in plan_tasks(src, targets, start=start_d, end=end_d, store=ro, calendar=cal, now=now_utc):
                res = db.ingest(src.fetch(task))
                bars_n += res.bars_upserted
                pts_n += res.points_upserted
        out["synced"] = True
        out["bars_upserted"] = bars_n
        out["points_upserted"] = pts_n
    return out


def _cmd_search(args: argparse.Namespace) -> int:
    out: dict[str, Any] = {"query": args.query}
    if args.db and args.db.is_file():
        ro = ReadStore.open(args.db)
        out["local"] = ro.search(args.query, limit=args.limit)
    if args.remote or not out.get("local"):
        cands = resolve(args.query, currency=args.currency, limit=args.limit)
        out["remote"] = [{"pick": i, **c.to_dict()} for i, c in enumerate(cands, 1)]
    print(json.dumps(out, indent=2))
    return 0


def _cmd_track(args: argparse.Namespace) -> int:
    db = MarketDB(args.db)
    cands = resolve(args.query, currency=args.currency, limit=10)
    fetchable = [c for c in cands if c.fetchable_by]
    if not fetchable:
        print(
            json.dumps(
                {
                    "status": "no_official_source",
                    "query": args.query,
                    "candidates": [c.to_dict() for c in cands],
                },
                indent=2,
            )
        )
        return 2
    if args.pick is not None:
        if not (1 <= args.pick <= len(fetchable)):
            raise MarketDataError(f"--pick must be between 1 and {len(fetchable)}", code="validation_error")
        chosen = fetchable[args.pick - 1]
    elif len(fetchable) == 1:
        chosen = fetchable[0]
    else:
        print(
            json.dumps(
                {
                    "status": "ambiguous",
                    "query": args.query,
                    "hint": "Re-run with --currency <CCY> or --pick <number>.",
                    "candidates": [{"pick": i, **c.to_dict()} for i, c in enumerate(fetchable, 1)],
                },
                indent=2,
            )
        )
        return 2
    result = _ingest_candidate(db, chosen, sync_now=args.sync, lookback_days=args.lookback_days)
    print(json.dumps(result, indent=2))
    return 0


def _cmd_get(args: argparse.Namespace) -> int:
    db = MarketDB(args.db)
    ro = ReadStore.open(args.db)
    qs = QueryService(ro)
    res = qs.get(args.query, on=args.on)
    if res.get("status") == "ok":
        print(json.dumps(res, indent=2))
        return 0
    if args.offline:
        print(json.dumps(res, indent=2))
        return 0 if res.get("status") == "ok" else 2
    # Auto-resolve and fetch from official venue if uniquely matched
    cands = [c for c in resolve(args.query, currency=args.currency, limit=10) if c.fetchable_by]
    if len(cands) == 1:
        _ingest_candidate(db, cands[0], sync_now=True, lookback_days=args.lookback_days)
        res = QueryService(ReadStore.open(args.db)).get(cands[0].instrument_id, on=args.on)
        print(json.dumps(res, indent=2))
        return 0
    print(
        json.dumps(
            {
                "status": "ambiguous" if cands else "not_found",
                "query": args.query,
                "hint": "Use --currency <CCY> or `eod-data track --db <db> <query> --pick <N> --sync`.",
                "candidates": [{"pick": i, **c.to_dict()} for i, c in enumerate(cands, 1)],
            },
            indent=2,
        )
    )
    return 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="eod-data", description="Zero-dependency EOD market-data CLI.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize a SQLite MarketDB (from config or --preset macro).")
    p_init.add_argument("--db", type=Path, required=True, help="Target SQLite database path.")
    p_init.add_argument("--config", type=Path, default=None, help="Optional JSON or YAML config path.")
    p_init.add_argument("--preset", choices=["macro"], default=None, help="Seed built-in macro/rates/energy preset.")
    p_init.set_defaults(func=_cmd_init)

    p_ins = sub.add_parser("inspect", help="Summarize a SQLite MarketDB or legacy CSV store.")
    p_ins.add_argument("--store", type=Path, required=True, help="Path to SQLite DB or legacy CSV.")
    p_ins.add_argument("--snapshot", action="store_true", help="Open SQLite store as immutable snapshot.")
    p_ins.set_defaults(func=_cmd_inspect)

    p_sync = sub.add_parser("sync", help="Plan and ingest missing EOD sessions from DB subscriptions or config.")
    p_sync.add_argument("--db", type=Path, required=True, help="SQLite MarketDB path.")
    p_sync.add_argument("--config", type=Path, default=None, help="Optional JSON or YAML sync config.")
    p_sync.add_argument("--source", action="append", default=[], help="Limit to specific source(s).")
    p_sync.add_argument("--start", default=None, help="Start date YYYY-MM-DD.")
    p_sync.add_argument("--end", default=None, help="End date YYYY-MM-DD.")
    p_sync.add_argument("--lookback-days", type=int, default=30, help="Default lookback window if --start omitted.")
    p_sync.add_argument("--dry-run", action="store_true", help="Plan tasks without fetching or writing.")
    p_sync.add_argument(
        "--workers",
        type=int,
        default=0,
        help="Concurrent source fetch workers (0=auto up to 6, 1=sequential).",
    )
    p_sync.set_defaults(func=_cmd_sync)

    p_chk = sub.add_parser("check", help="Run cross-provider reconciliation, jump, staleness, and FX checks.")
    p_chk.add_argument("--db", type=Path, required=True, help="SQLite MarketDB path.")
    p_chk.add_argument("--snapshot", action="store_true", help="Open as immutable snapshot.")
    p_chk.add_argument("--as-of", default=None, help="Reference date YYYY-MM-DD.")
    p_chk.add_argument("--jump-threshold", type=float, default=0.25, help="Single-day move warning threshold.")
    p_chk.add_argument(
        "--divergence-threshold", type=float, default=0.01, help="Cross-provider divergence error threshold."
    )
    p_chk.add_argument("--base-currency", default=None, help="Optional base currency for FX coverage check.")
    p_chk.set_defaults(func=_cmd_check)

    p_exp = sub.add_parser("export", help="Export resolved bars to CSV, JSON, or legacy 13-col CSV.")
    p_exp.add_argument("--db", type=Path, required=True, help="SQLite MarketDB path.")
    p_exp.add_argument("--out", type=Path, required=True, help="Output file path.")
    p_exp.add_argument("--format", choices=["csv", "json", "legacy-csv"], default=None)
    p_exp.add_argument("--adjustment", choices=["split", "total_return", "as_traded"], default="split")
    p_exp.add_argument("--base-currency", default="EUR", help="Base currency for legacy-csv export.")
    p_exp.add_argument("--snapshot", action="store_true", help="Open as immutable snapshot.")
    p_exp.set_defaults(func=_cmd_export)

    p_imp = sub.add_parser("import", help="Import a legacy 13-column CSV into SQLite MarketDB.")
    p_imp.add_argument("--db", type=Path, required=True, help="SQLite MarketDB path.")
    p_imp.add_argument("--source", type=Path, required=True, help="Legacy CSV path.")
    p_imp.set_defaults(func=_cmd_import)

    p_snap = sub.add_parser("snapshot", help="Export a self-contained immutable-safe SQLite snapshot (VACUUM INTO).")
    p_snap.add_argument("--db", type=Path, required=True, help="Live SQLite MarketDB path.")
    p_snap.add_argument("--out", type=Path, required=True, help="Snapshot output path.")
    p_snap.add_argument("--overwrite", action="store_true", help="Overwrite existing snapshot file.")
    p_snap.set_defaults(func=_cmd_snapshot)

    p_srch = sub.add_parser("search", help="Search tracked instruments locally and/or discover official venues.")
    p_srch.add_argument("query", help="Company name, ETF, ticker, ISIN, or macro/commodity alias.")
    p_srch.add_argument("--db", type=Path, default=None, help="Optional SQLite DB to search locally first.")
    p_srch.add_argument("--currency", default=None, help="Optional currency filter (e.g. EUR, USD, GBP).")
    p_srch.add_argument("--remote", action="store_true", help="Always query official remote venues.")
    p_srch.add_argument("--limit", type=int, default=10, help="Max results.")
    p_srch.set_defaults(func=_cmd_search)

    p_trk = sub.add_parser("track", help="Resolve and subscribe an instrument into the SQLite DB.")
    p_trk.add_argument("query", help="Company name, ETF, ticker, ISIN, or macro alias.")
    p_trk.add_argument("--db", type=Path, required=True, help="SQLite MarketDB path.")
    p_trk.add_argument("--currency", default=None, help="Disambiguate by currency (e.g. EUR, USD, GBP).")
    p_trk.add_argument("--pick", type=int, default=None, help="Select 1-based candidate number from search output.")
    p_trk.add_argument("--sync", action="store_true", help="Immediately fetch recent history after tracking.")
    p_trk.add_argument("--lookback-days", type=int, default=14, help="Lookback window when --sync is set.")
    p_trk.set_defaults(func=_cmd_track)

    p_get = sub.add_parser("get", help="Lookup latest price/rate/curve locally, or auto-fetch & track if unique.")
    p_get.add_argument("query", help="Name, ticker, ISIN, FX pair, or curve ID.")
    p_get.add_argument("--db", type=Path, required=True, help="SQLite MarketDB path.")
    p_get.add_argument("--currency", default=None, help="Optional currency filter for remote resolution.")
    p_get.add_argument("--on", default=None, help="Optional reference date YYYY-MM-DD.")
    p_get.add_argument("--offline", action="store_true", help="Read local DB only; do not fetch remotely.")
    p_get.add_argument("--lookback-days", type=int, default=14, help="Lookback window when auto-fetching.")
    p_get.set_defaults(func=_cmd_get)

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
