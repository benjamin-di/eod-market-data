"""Synthetic offline tests for Slice 1 FX Hub: ECB/BoC/BIS/IMF bulk sources, pivot triangulation, backfill, and exports."""

from __future__ import annotations

import io
import json
import stat
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest

from eod_market_data import (
    Batch,
    Instrument,
    MarketDB,
    Point,
    ProviderSchemaError,
    QueryService,
    ReadStore,
    ValidationError,
    cli,
)
from eod_market_data.cli import _builtin_source
from eod_market_data.exports import export_fx_files
from eod_market_data.mcp_app import BackgroundMacroSync
from eod_market_data.sources import (
    BankOfCanadaSource,
    BisFxSource,
    EcbExrSource,
    FetchTarget,
    FetchTask,
    ImfFxSource,
    parse_bis_fx_csv,
    parse_ecb_exr_csv,
)
from eod_market_data.sources.base import ALLOWED_EGRESS_HOSTS
from eod_market_data.sources.sovereign_rates import IMF_CURRENCY_CODES
from eod_market_data.symbology import DEFAULT_FX_SOURCE_POLICY, macro_preset_candidates, targets_from_instruments

# ---------------------------------------------------------------------------
# 1. Official bulk FX sources (ECB, BoC all-27, BIS, IMF BWP)
# ---------------------------------------------------------------------------


def test_ecb_exr_source_bulk_and_filtering() -> None:
    csv_payload = (
        b"KEY,FREQ,CURRENCY,CURRENCY_DENOM,EXR_TYPE,EXR_SUFFIX,TIME_PERIOD,OBS_VALUE\n"
        b"EXR.D.USD.EUR.SP00.A,D,USD,EUR,SP00,A,2026-03-19,1.0850\n"
        b"EXR.D.THB.EUR.SP00.A,D,THB,EUR,SP00,A,2026-03-19,36.50\n"
        b"EXR.D.EUR.EUR.SP00.A,D,EUR,EUR,SP00,A,2026-03-19,1.00\n"
        b"EXR.D.BAD1.EUR.SP00.A,D,BAD1,EUR,SP00,A,2026-03-19,1.23\n"
        b"EXR.D.JPY.EUR.SP00.A,D,JPY,EUR,SP00,A,2026-03-19,NaN\n"
        b"EXR.D.GBP.EUR.SP00.A,D,GBP,EUR,SP00,A,2026-03-19,-0.85\n"
        b"EXR.D.CHF.EUR.SP00.A,D,CHF,EUR,SP00,A,2026-03-19,0\n"
        b"EXR.D.CAD.EUR.SP00.A,D,CAD,EUR,SP00,A,2026-03-19,1.5520\n"
    )

    seen_urls: list[str] = []

    def fake_get(url: str, **_kw) -> bytes:
        seen_urls.append(url)
        return csv_payload

    src = EcbExrSource(get_bytes=fake_get)
    assert src.name == "ecb"
    assert src.granularity == "symbol_batch"
    assert isinstance(_builtin_source("ecb", None), EcbExrSource)

    # Bulk wildcard target returns all valid 3-letter non-EUR currencies
    batch = src.fetch(FetchTask("ecb", (FetchTarget("FX:EUR/USD", "EUR/*"),), date(2026, 3, 19), date(2026, 3, 19)))
    assert seen_urls == [
        "https://data-api.ecb.europa.eu/service/data/EXR/D..EUR.SP00.A"
        "?startPeriod=2026-03-19&endPeriod=2026-03-19&format=csvdata"
    ]
    by_sid = {p.series_id: p for p in batch.points}
    assert set(by_sid) == {"EUR/USD", "EUR/THB", "EUR/CAD"}
    assert by_sid["EUR/THB"].value == pytest.approx(36.50)
    assert by_sid["EUR/THB"].provider == "ecb"
    assert by_sid["EUR/THB"].field == "fx_rate"

    # Specific target filters cleanly
    single = src.fetch(FetchTask("ecb", (FetchTarget("FX:EUR/USD", "EUR/USD"),), date(2026, 3, 19), date(2026, 3, 19)))
    assert [p.series_id for p in single.points] == ["EUR/USD"]

    with pytest.raises(ProviderSchemaError):
        parse_ecb_exr_csv("BAD_COL,VAL\n1,2\n")


def test_boc_all_27_fx_bulk_persistence_and_single_pair() -> None:
    ccys_27 = [
        "AUD",
        "BRL",
        "CNY",
        "EUR",
        "HKD",
        "INR",
        "IDR",
        "JPY",
        "MYR",
        "MXN",
        "NZD",
        "NOK",
        "PEN",
        "RUB",
        "SAR",
        "SGD",
        "ZAR",
        "KRW",
        "SEK",
        "CHF",
        "TWD",
        "THB",
        "TRY",
        "GBP",
        "USD",
        "VND",
        "AED",
    ]
    assert len(ccys_27) == 27
    row = {"d": "2026-03-19", **{f"FX{c}CAD": {"v": f"{1.1 + i * 0.01:.4f}"} for i, c in enumerate(ccys_27)}}
    raw = json.dumps({"observations": [row]}).encode("utf-8")

    src = BankOfCanadaSource(mode="fx", get_bytes=lambda _u, **_k: raw)

    # Wildcard bulk target persists all 27 XXX/CAD pairs
    bulk_batch = src.fetch(
        FetchTask("boc", (FetchTarget("FX:USD/CAD", "*/CAD"),), date(2026, 3, 19), date(2026, 3, 19))
    )
    assert len(bulk_batch.points) == 27
    assert {p.series_id for p in bulk_batch.points} == {f"{c}/CAD" for c in ccys_27}

    # Single-pair target preserves existing single-pair filtering
    single_batch = src.fetch(
        FetchTask("boc", (FetchTarget("FX:USD/CAD", "USD/CAD"),), date(2026, 3, 19), date(2026, 3, 19))
    )
    assert [p.series_id for p in single_batch.points] == ["USD/CAD"]

    # Invalid non-CAD pair still raises ValidationError
    with pytest.raises(ValidationError):
        src.fetch(FetchTask("boc", (FetchTarget("FX:USD/EUR", "USD/EUR"),), date(2026, 3, 19), date(2026, 3, 19)))


def test_bis_fx_source_and_egress_allowlist() -> None:
    assert "stats.bis.org" in ALLOWED_EGRESS_HOSTS
    assert isinstance(_builtin_source("bis", None), BisFxSource)

    bis_csv = (
        b"DATAFLOW,FREQ,REF_AREA,CURRENCY,COLLECTION,TIME_PERIOD,OBS_VALUE\n"
        b"BIS:WS_XRU(1.0),D,AE,AED,A,2026-03-19,3.6725\n"
        b"BIS:WS_XRU(1.0),D,XM,EUR: Euro,A,2026-03-19,0.9200\n"
        b"BIS:WS_XRU(1.0),D,US,USD,A,2026-03-19,1.0000\n"
        b"BIS:WS_XRU(1.0),D,XX,BAD1,A,2026-03-19,2.0000\n"
        b"BIS:WS_XRU(1.0),D,JP,JPY,A,2026-03-19,NaN\n"
        b"BIS:WS_XRU(1.0),D,GB,GBP,A,2026-03-19,0\n"
        b"BIS:WS_XRU(1.0),D,TH,THB,A,2026-03-19,33.65\n"
    )

    seen_urls: list[str] = []

    def fake_get(url: str, **_kw) -> bytes:
        seen_urls.append(url)
        return bis_csv

    src = BisFxSource(get_bytes=fake_get)
    assert src.name == "bis"
    assert src.granularity == "symbol_batch"

    batch = src.fetch(FetchTask("bis", (FetchTarget("FX:USD/JPY", "USD/*"),), date(2026, 3, 19), date(2026, 3, 19)))
    assert seen_urls == [
        "https://stats.bis.org/api/v2/data/dataflow/BIS/WS_XRU/1.0/D...A"
        "?startPeriod=2026-03-19&endPeriod=2026-03-19&format=csv"
    ]
    by_sid = {p.series_id: p for p in batch.points}
    assert set(by_sid) == {"USD/AED", "USD/EUR", "USD/THB"}
    assert by_sid["USD/AED"].value == pytest.approx(3.6725)
    assert by_sid["USD/EUR"].value == pytest.approx(0.9200)
    assert by_sid["USD/AED"].provider == "bis"
    assert by_sid["USD/AED"].field == "fx_rate"

    with pytest.raises(ProviderSchemaError):
        parse_bis_fx_csv("COL1,COL2\na,b\n")


def test_imf_fx_source_includes_botswana_pula_and_wildcard() -> None:
    assert IMF_CURRENCY_CODES["Botswana pula"] == "BWP"
    assert IMF_CURRENCY_CODES["U.A.E. dirham"] == "AED"
    assert IMF_CURRENCY_CODES["U.S. dollar"] == "USD"
    assert IMF_CURRENCY_CODES["Euro"] == "EUR"

    tsv = (
        b"SDRs per Currency unit for period March 19, 2026 - March 19, 2026\n"
        b"Currency\tMarch 19, 2026\n"
        b"Euro\t0.815000\n"
        b"Botswana pula\t0.055000\n"
        b"U.S. dollar\t0.750000\n"
        b"Thai baht\tNA\n"
        b"\n"
        b"Currency units per SDR\n"
        b"Euro\t1.226994\n"
    )

    src = ImfFxSource(get_bytes=lambda _u, **_k: tsv)
    batch = src.fetch(FetchTask("imf_fx", (FetchTarget("FX:USD/XDR", "*/XDR"),), date(2026, 3, 19), date(2026, 3, 19)))
    by_sid = {p.series_id: p for p in batch.points}
    assert set(by_sid) == {"EUR/XDR", "BWP/XDR", "USD/XDR"}
    assert by_sid["BWP/XDR"].value == pytest.approx(0.055)
    assert by_sid["BWP/XDR"].provider == "imf_fx"


def test_macro_preset_wiring_and_fx_policy_seeding(tmp_path: Path) -> None:
    cands = macro_preset_candidates()
    tmap = targets_from_instruments([c.to_instrument() for c in cands])
    for src_name in ("ecb", "boc", "bis", "imf_fx"):
        assert src_name in tmap

    db_path = tmp_path / "macro.db"
    buf = io.StringIO()
    with patch("sys.stdout", buf):
        rc = cli.main(["init", "--db", str(db_path), "--preset", "macro"])
    assert rc == 0

    ro = ReadStore.open(db_path)
    assert ro.source_policy("fx_rate") == list(DEFAULT_FX_SOURCE_POLICY)
    assert ro.source_policy("fx_rate") == ["ecb", "boc", "hkma", "bis", "imf_fx"]

    # Re-running init --preset macro does NOT overwrite a custom fx_rate policy
    db = MarketDB(db_path)
    db.set_source_policy("fx_rate", ["bis", "ecb"])
    buf2 = io.StringIO()
    with patch("sys.stdout", buf2):
        rc2 = cli.main(["init", "--db", str(db_path), "--preset", "macro"])
    assert rc2 == 0
    assert ReadStore.open(db_path).source_policy("fx_rate") == ["bis", "ecb"]


# ---------------------------------------------------------------------------
# 2. Pivot triangulation, RMB/CNY/CNH semantics, and fx_series
# ---------------------------------------------------------------------------


def test_fx_rate_pivot_triangulation_rmb_cnh_and_staleness(tmp_path: Path) -> None:
    db_path = tmp_path / "fx.db"
    db = MarketDB(db_path)
    db.set_source_policy("fx_rate", ["ecb", "boc", "hkma", "bis", "imf_fx"])
    d1 = date(2026, 3, 18)
    d2 = date(2026, 3, 19)
    stale_d = date(2026, 3, 1)

    db.ingest(
        Batch(
            source="seed-fx",
            points=(
                # Direct ECB
                Point("EUR/USD", d2, "ecb", "fx_rate", 1.10),
                Point("EUR/CNY", d2, "ecb", "fx_rate", 7.80),
                # BoC CAD pairs for EUR/TWD via CAD (leg dates differ: d1 vs d2 -> min is d1)
                Point("EUR/CAD", d2, "boc", "fx_rate", 1.50),
                Point("TWD/CAD", d1, "boc", "fx_rate", 0.045),
                # BIS USD pairs for EUR/AED via USD (same-provider)
                Point("USD/EUR", d2, "bis", "fx_rate", 0.90),
                Point("USD/AED", d2, "bis", "fx_rate", 3.6725),
                # Cross-provider leg: BIS has USD/OMR only on d2 (no USD/EUR on d1 -> cross-provider ecb+bis)
                Point("USD/OMR", d1, "bis", "fx_rate", 0.3850),
                Point("EUR/USD", d1, "ecb", "fx_rate", 1.08),
                # IMF XDR pairs for EUR/BWP via XDR
                Point("EUR/XDR", d2, "imf_fx", "fx_rate", 0.82),
                Point("BWP/XDR", d2, "imf_fx", "fx_rate", 0.055),
                # Stale currency leg (outside max_staleness_days=7)
                Point("EUR/XDR", stale_d, "imf_fx", "fx_rate", 0.81),
                Point("MUR/XDR", stale_d, "imf_fx", "fx_rate", 0.016),
            ),
        )
    )

    ro = ReadStore.open(db_path)

    # 1. EUR/TWD via CAD (same-provider boc, min(d1, d2) == d1)
    twd = ro.fx_rate("EUR", "TWD", d2)
    assert twd is not None
    assert twd[0] == pytest.approx(1.50 / 0.045)
    assert twd[1] == d1
    assert twd[2] == "boc (via CAD)"

    # 2. EUR/AED via USD (same-provider bis)
    aed = ro.fx_rate("EUR", "AED", d2)
    assert aed is not None
    assert aed[0] == pytest.approx(3.6725 / 0.90)
    assert aed[1] == d2
    assert aed[2] == "bis (via USD)"

    # 3. EUR/OMR on d1 via USD (cross-provider ecb+bis since bis has no USD/EUR on d1)
    omr = ro.fx_rate("EUR", "OMR", d1)
    assert omr is not None
    assert omr[0] == pytest.approx(1.08 * 0.3850)
    assert omr[1] == d1
    assert omr[2] == "ecb+bis (via USD)"

    # 4. EUR/BWP via XDR (same-provider imf_fx)
    bwp = ro.fx_rate("EUR", "BWP", d2)
    assert bwp is not None
    assert bwp[0] == pytest.approx(0.82 / 0.055)
    assert bwp[1] == d2
    assert bwp[2] == "imf_fx (via XDR)"

    # 5. RMB -> CNY alias, while CNH remains distinct from CNY
    rmb = ro.fx_rate("EUR", "RMB", d2)
    assert rmb is not None
    assert rmb[0] == pytest.approx(7.80)
    assert rmb[2] == "ecb"
    assert ro.fx_rate("RMB", "CNY", d2) == (1.0, d2, "identity")
    assert ro.fx_rate("EUR", "CNH", d2) is None
    assert ro.fx_rate("CNH", "CNY", d2) is None

    # 6. Staleness enforced on both legs
    assert ro.fx_rate("EUR", "MUR", d2, max_staleness_days=7) is None
    assert ro.fx_rate("EUR", "MUR", d2, max_staleness_days=30) is not None

    # 7. fx_series & QueryService.get_fx_series
    series = ro.fx_series("EUR", "TWD", d1, d2)
    assert len(series) >= 1
    assert series[-1].trade_date == d2
    assert series[-1].value == pytest.approx(1.50 / 0.045)
    assert series[-1].provider == "boc (via CAD)"

    qs = QueryService(ro)
    res = qs.get_fx_series("EUR", "AED", start=d1, end=d2)
    assert res["base_ccy"] == "EUR"
    assert res["quote_ccy"] == "AED"
    assert res["total"] == 1
    assert res["points"][0]["date"] == d2.isoformat()
    assert res["points"][0]["value"] == pytest.approx(3.6725 / 0.90)
    assert res["points"][0]["provider"] == "bis (via USD)"


# ---------------------------------------------------------------------------
# 3. BackgroundMacroSync initial_lookback_days & non-fatal export hook
# ---------------------------------------------------------------------------


def test_background_macro_sync_initial_lookback_and_incremental(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "sync.db"
    db = MarketDB(db_path)
    db.ingest(
        Batch(
            source="seed",
            instruments=(
                Instrument(
                    "FX:EUR/USD",
                    "fx",
                    "currency",
                    "USD",
                    None,
                    "ECB FX",
                    {"tracked": True, "sources": {"ecb": "EUR/*"}},
                ),
            ),
        )
    )

    seen_spans: list[int] = []

    class _FakeEcb:
        name = "ecb"
        basis = "unadjusted"
        granularity = "symbol_batch"

        def fetch(self, task: FetchTask) -> Batch:
            seen_spans.append((task.end_date - task.start_date).days)
            return Batch(
                source="ecb",
                points=(Point("EUR/USD", task.end_date - timedelta(days=1), "ecb", "fx_rate", 1.12),),
            )

    import eod_market_data.mcp_app as mcp_app_mod

    monkeypatch.setattr(mcp_app_mod, "_builtin_source", lambda name, _cal: _FakeEcb())

    export_dir = tmp_path / "exports"
    syncer = BackgroundMacroSync(
        db_path,
        lookback_days=14,
        initial_lookback_days=1825,
        export_dir=export_dir,
    )

    # First cycle: 0 stored points -> uses initial_lookback_days (~1825 days)
    syncer.sync_once()
    assert len(seen_spans) == 1
    assert seen_spans[0] >= 1800
    assert syncer.last_error is None
    assert (export_dir / "fx-rates.json").is_file()
    assert (export_dir / "fx-history.json").is_file()

    # Second cycle: points exist -> uses routine lookback_days (<= 14 days)
    syncer.sync_once()
    assert len(seen_spans) == 2
    assert seen_spans[1] <= 14

    # Export failure is non-fatal and logged without crashing sync_once
    def _boom(_store, _dir):
        raise OSError("disk full")

    monkeypatch.setattr(mcp_app_mod, "export_fx_files", _boom)
    syncer.sync_once()
    assert syncer.last_sync_at is not None


# ---------------------------------------------------------------------------
# 4. Atomic :ro FX export schemas (fx-rates/1 + fx-history/1) and permissions
# ---------------------------------------------------------------------------


def test_atomic_fx_export_schemas_and_permissions(tmp_path: Path) -> None:
    db_path = tmp_path / "export.db"
    db = MarketDB(db_path)
    db.set_source_policy("fx_rate", ["ecb", "boc", "hkma", "bis", "imf_fx"])
    d1 = date(2026, 3, 18)
    d2 = date(2026, 3, 19)

    db.ingest(
        Batch(
            source="seed",
            points=(
                # Direct ECB (wins over BIS for THB on d2)
                Point("EUR/THB", d1, "ecb", "fx_rate", 36.25),
                Point("EUR/THB", d2, "ecb", "fx_rate", 36.50),
                Point("EUR/USD", d2, "ecb", "fx_rate", 1.10),
                # BIS USD/EUR + USD/THB + USD/AED on d2
                Point("USD/EUR", d2, "bis", "fx_rate", 0.90),
                Point("USD/THB", d2, "bis", "fx_rate", 33.99),
                Point("USD/AED", d2, "bis", "fx_rate", 3.6725),
                # BoC CAD pairs for TWD on d2
                Point("EUR/CAD", d2, "boc", "fx_rate", 1.50),
                Point("TWD/CAD", d2, "boc", "fx_rate", 0.045),
            ),
        )
    )

    out_dir = tmp_path / "ro-exports"
    stats = export_fx_files(ReadStore.open(db_path), out_dir)
    assert stats["as_of"] == "2026-03-19"

    rates_path = out_dir / "fx-rates.json"
    history_path = out_dir / "fx-history.json"
    assert stat.S_IMODE(out_dir.stat().st_mode) == 0o755
    assert stat.S_IMODE(rates_path.stat().st_mode) == 0o644
    assert stat.S_IMODE(history_path.stat().st_mode) == 0o644

    rates_doc = json.loads(rates_path.read_text(encoding="utf-8"))
    assert rates_doc["schema"] == "fx-rates/1"
    assert rates_doc["base"] == "EUR"
    assert rates_doc["as_of"] == "2026-03-19"
    assert "EUR" not in rates_doc["rates"]
    assert list(rates_doc["rates"].keys()) == sorted(rates_doc["rates"].keys())
    assert rates_doc["rates"]["THB"] == {"rate": "36.5", "date": "2026-03-19"}
    assert Decimal(rates_doc["rates"]["AED"]["rate"]) == pytest.approx(Decimal(str(3.6725 / 0.90)), rel=Decimal("1e-9"))
    assert Decimal(rates_doc["rates"]["TWD"]["rate"]) == pytest.approx(Decimal(str(1.50 / 0.045)), rel=Decimal("1e-9"))

    history_doc = json.loads(history_path.read_text(encoding="utf-8"))
    assert history_doc["schema"] == "fx-history/1"
    assert history_doc["base"] == "EUR"
    assert history_doc["exported_at"].endswith("Z")

    rows = history_doc["rates"]
    # Sorted by (date, currency) and deduplicated per (currency, date)
    keys = [(r["date"], r["currency"]) for r in rows]
    assert keys == sorted(keys)
    assert len(keys) == len(set(keys))

    by_key = {(r["date"], r["currency"]): r for r in rows}
    # THB on d2 resolved by ecb (not bis) and eur_per == 1 / 36.5
    thb_d2 = by_key[("2026-03-19", "THB")]
    assert thb_d2["provider"] == "ecb"
    assert Decimal(thb_d2["eur_per"]) == pytest.approx(Decimal(1) / Decimal("36.5"), rel=Decimal("1e-9"))
    # AED on d2 resolved via bis (USD pivot)
    aed_d2 = by_key[("2026-03-19", "AED")]
    assert aed_d2["provider"] == "bis (via USD)"
    assert Decimal(aed_d2["eur_per"]) > 0


def test_background_macro_sync_backfills_history_once_except_daily_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sources that serve history are filled once, also on upgraded databases; daily-file sources never are."""
    db_path = tmp_path / "sync_guard.db"
    db = MarketDB(db_path)
    db.ingest(
        Batch(
            source="seed",
            instruments=(
                Instrument(
                    "SWAP_USD:5Y",
                    "rate",
                    "yield_pct",
                    "USD",
                    None,
                    "USD 5Y Swap",
                    {"tracked": True, "sources": {"dtcc_sdr": "5Y"}},
                ),
                Instrument(
                    "FX:USD/CAD",
                    "fx",
                    "currency",
                    "CAD",
                    None,
                    "BoC FX",
                    {"tracked": True, "sources": {"boc": "ALL"}},
                ),
                Instrument(
                    "CA_BOND:10Y",
                    "rate",
                    "yield_pct",
                    "CAD",
                    None,
                    "BoC 10Y",
                    {"tracked": True, "sources": {"boc_yields": "10Y"}},
                ),
            ),
            # Simulate an upgraded DB that already has USD/CAD (only 1 BoC FX series)
            points=(Point("USD/CAD", date.today() - timedelta(days=1), "boc", "fx_rate", 1.38),),
        )
    )

    spans_by_source: dict[str, list[int]] = {}

    class _FakeSrc:
        def __init__(self, src_name: str) -> None:
            self.src_name = src_name
            self.name = "boc" if src_name in {"boc", "boc_yields"} else src_name
            self.basis = "unadjusted"
            self.granularity = "venue_date" if src_name == "dtcc_sdr" else "symbol_batch"

        def fetch(self, task: FetchTask) -> Batch:
            spans_by_source.setdefault(self.src_name, []).append((task.end_date - task.start_date).days)
            if self.src_name == "boc":
                d = task.end_date - timedelta(days=1)
                return Batch(
                    source="boc",
                    points=(
                        Point("USD/CAD", d, "boc", "fx_rate", 1.38),
                        Point("TWD/CAD", d, "boc", "fx_rate", 0.043),
                    ),
                )
            if self.src_name == "boc_yields":
                return Batch(source="boc", points=(Point("BOC_PAR:10Y", task.end_date, "boc", "yield_pct", 0.03),))
            return Batch(source=self.name)

    import eod_market_data.mcp_app as mcp_app_mod

    monkeypatch.setattr(mcp_app_mod, "_builtin_source", lambda name, _cal: _FakeSrc(name))

    syncer = BackgroundMacroSync(db_path, lookback_days=14, initial_lookback_days=1825)
    syncer.sync_once()

    # dtcc_sdr serves one file per day, so it stays within lookback_days=14
    assert len(spans_by_source.get("dtcc_sdr", [])) <= 15
    assert all(s == 0 for s in spans_by_source.get("dtcc_sdr", []))
    # Both BoC feeds are filled 5 years back even though the database already held recent BoC data
    assert len(spans_by_source["boc_yields"]) == 1
    assert spans_by_source["boc_yields"][0] >= 1800
    assert spans_by_source["boc"][0] >= 1800

    # Next cycle: the completed backfill is remembered, so only the routine window is fetched
    spans_by_source.clear()
    syncer.sync_once()
    assert spans_by_source["boc"][0] <= 14
    assert spans_by_source["boc_yields"][0] <= 14


def test_pivot_triangulation_respects_provider_policy_over_pivot_order(tmp_path: Path) -> None:
    """Provider policy order must take precedence over pivot order in fx_rate, fx_series, and export_fx_files."""
    db_path = tmp_path / "policy_pivot.db"
    db = MarketDB(db_path)
    db.set_source_policy("fx_rate", ["ecb", "boc", "hkma", "bis", "imf_fx"])
    d = date(2026, 4, 15)

    db.ingest(
        Batch(
            source="seed",
            points=(
                # Non-EUR cross GBP/JPY: ECB via EUR should beat BoC via CAD
                Point("EUR/GBP", d, "ecb", "fx_rate", 0.85),
                Point("EUR/JPY", d, "ecb", "fx_rate", 170.0),
                Point("GBP/CAD", d, "boc", "fx_rate", 1.75),
                Point("JPY/CAD", d, "boc", "fx_rate", 0.00875),
                # EUR/SGD: HKMA via HKD should beat BIS via USD under policy [ecb, boc, hkma, bis, imf_fx]
                Point("EUR/HKD", d, "hkma", "fx_rate", 8.50),
                Point("SGD/HKD", d, "hkma", "fx_rate", 5.80),
                Point("USD/EUR", d, "bis", "fx_rate", 0.90),
                Point("USD/SGD", d, "bis", "fx_rate", 1.35),
            ),
        )
    )

    ro = ReadStore.open(db_path)

    # 1. GBP/JPY prefers ecb (via EUR) over boc (via CAD)
    gbp_jpy = ro.fx_rate("GBP", "JPY", d)
    assert gbp_jpy is not None
    assert gbp_jpy[2] == "ecb (via EUR)"
    assert gbp_jpy[0] == pytest.approx(170.0 / 0.85, rel=1e-9)

    # Explicit providers list also respected
    gbp_jpy_explicit = ro.fx_rate("GBP", "JPY", d, providers=["ecb", "boc"])
    assert gbp_jpy_explicit is not None
    assert gbp_jpy_explicit[2] == "ecb (via EUR)"

    # 2. EUR/SGD prefers hkma (via HKD) over bis (via USD) in fx_rate, fx_series, and export_fx_files
    eur_sgd = ro.fx_rate("EUR", "SGD", d)
    assert eur_sgd is not None
    assert eur_sgd[2] == "hkma (via HKD)"
    assert eur_sgd[0] == pytest.approx(8.50 / 5.80, rel=1e-9)

    sgd_series = ro.fx_series("EUR", "SGD", start=d, end=d)
    assert len(sgd_series) == 1
    assert sgd_series[0].provider == "hkma (via HKD)"

    out_dir = tmp_path / "exports"
    export_fx_files(ro, out_dir)
    hist = json.loads((out_dir / "fx-history.json").read_text(encoding="utf-8"))
    sgd_rows = [r for r in hist["rates"] if r["currency"] == "SGD" and r["date"] == "2026-04-15"]
    assert len(sgd_rows) == 1
    assert sgd_rows[0]["provider"] == "hkma (via HKD)"
