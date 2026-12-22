"""Offline regression tests for 0.12: one FX resolver, isolated sync, source health, units, and aliases."""

from __future__ import annotations

import itertools
import json
import random
import urllib.error
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from eod_market_data import (
    Bar,
    Batch,
    CorporateAction,
    Instrument,
    MarketDB,
    Point,
    ProviderNoDataError,
    ProviderRateLimitError,
    ProviderSchemaError,
    ProviderUnavailableError,
    QueryService,
    ReadStore,
    ValidationError,
    cli,
)
from eod_market_data import mcp_app as mcp_app_mod
from eod_market_data.calendars import default_calendar
from eod_market_data.exports import export_fx_files
from eod_market_data.fx import FxBook
from eod_market_data.quality import check_points
from eod_market_data.sources import (
    BankOfCanadaSource,
    BisFxSource,
    BoeYieldCurveSource,
    EcbExrSource,
    FetchTarget,
    FetchTask,
    MofJgbSource,
    NyFedRatesSource,
    TreasurySource,
    parse_bis_fx_csv,
    parse_boc_bcpi,
    parse_boc_fx,
    parse_boc_yields,
    parse_boe_curve_xlsx,
    parse_cboe_index_csv,
    parse_cme_term_sofr,
    parse_ecb_exr_csv,
    parse_eia_spot_html,
    parse_imf_sdr_tsv,
    parse_mof_jgb_csv,
    parse_nyfed_rates,
    parse_treasury_csv,
    plan_tasks,
)
from eod_market_data.sources import base as base_mod
from eod_market_data.sources.registry import SOURCE_INFO, builtin_source, source_info
from eod_market_data.symbology import (
    Candidate,
    macro_preset_candidates,
    resolve,
    resolve_alias,
    targets_from_instruments,
)
from eod_market_data.sync import run_sync, source_status

CAL = default_calendar()
NOW = datetime(2026, 3, 20, 6, 0, tzinfo=UTC)  # a Friday


def _db(tmp_path: Path, *points: Point, policy: tuple[str, ...] = ("ecb", "boc", "bis")) -> MarketDB:
    db = MarketDB(tmp_path / "m.db")
    db.set_source_policy("fx_rate", policy)
    if points:
        db.ingest(Batch(source="seed", points=points))
    return db


def _fx(pair: str, d: date, prov: str, val: float) -> Point:
    return Point(pair, d, prov, "fx_rate", val)


# --- FX: one resolver -------------------------------------------------------------------------------


def test_fresh_cross_beats_stale_direct_rate(tmp_path: Path) -> None:
    """A lagging provider's direct USD/GBP must not hide the newer rate via EUR."""
    old, new = date(2026, 3, 12), date(2026, 3, 19)
    db = _db(
        tmp_path,
        _fx("USD/GBP", old, "bis", 0.70),
        _fx("EUR/USD", old, "ecb", 1.10),
        _fx("EUR/GBP", old, "ecb", 0.88),
        _fx("EUR/USD", new, "ecb", 1.10),
        _fx("EUR/GBP", new, "ecb", 0.825),
    )
    ro = ReadStore.open(db.path)
    assert ro.fx_rate("USD", "GBP", date(2026, 3, 19)) == (pytest.approx(0.75), new, "ecb (via EUR)")
    # On equal dates provider policy decides, not directness.
    assert ro.fx_rate("USD", "GBP", old) == (pytest.approx(0.80), old, "ecb (via EUR)")
    assert ro.fx_rate("USD", "GBP", old, providers=["bis"]) == (0.70, old, "bis")


def test_without_policy_a_direct_quote_beats_a_cross_on_equal_dates(tmp_path: Path) -> None:
    d = date(2026, 3, 19)
    db = MarketDB(tmp_path / "m.db")
    db.ingest(
        Batch(
            source="seed",
            points=(_fx("EUR/USD", d, "aaa", 1.1), _fx("EUR/GBP", d, "aaa", 0.8), _fx("USD/GBP", d, "zzz", 0.7)),
        )
    )
    assert ReadStore.open(db.path).fx_rate("USD", "GBP", d) == (0.7, d, "zzz")


def test_fx_rate_always_equals_the_last_series_point(tmp_path: Path) -> None:
    """Providers with different holidays and lags must never make the two readers disagree."""
    days = [date(2026, 2, 2) + timedelta(days=i) for i in range(45)]
    points: list[Point] = []
    for i, d in enumerate(days):
        if d.weekday() < 5 and i % 11:
            points += [_fx("EUR/USD", d, "ecb", 1.1 + i / 1000), _fx("EUR/GBP", d, "ecb", 0.85 + i / 2000)]
        if d.weekday() < 5 and i % 7:
            points += [_fx("USD/CAD", d, "boc", 1.36 + i / 900), _fx("TWD/CAD", d, "boc", 0.044 + i / 9000)]
        if d.weekday() < 6 and i < 34:
            points += [_fx("USD/GBP", d, "bis", 0.77 + i / 1500), _fx("USD/OMR", d, "bis", 0.385)]
            points += [_fx("USD/EUR", d, "bis", 0.9 + i / 1300)]
    ro = ReadStore.open(_db(tmp_path, *points).path)
    checked = 0
    for base, quote in itertools.permutations(("EUR", "USD", "GBP", "CAD", "TWD", "OMR"), 2):
        series = ro.fx_series(base, quote, end=days[-1])
        walked = list(ro.fx_book().walk(base, quote))
        assert [(p.trade_date, p.value) for p in series] == [(v.on, v.rate) for v in walked]
        for on in days[20:]:
            rate = ro.fx_rate(base, quote, on)
            last = next((v for v in reversed(walked) if v.on <= on), None)
            if last is None or last.obs_date < on - timedelta(days=7):
                assert rate is None, (base, quote, on)
            else:
                assert rate == (last.rate, last.obs_date, last.provider), (base, quote, on)
            checked += 1
    assert checked == 30 * 25


def test_carried_leg_never_replaces_a_fresher_observation(tmp_path: Path) -> None:
    d1, d2 = date(2026, 3, 18), date(2026, 3, 19)
    db = _db(
        tmp_path,
        _fx("USD/GBP", d1, "boc", 0.75),
        _fx("GBP/CAD", date(2026, 3, 13), "bis", 1.80),
        _fx("USD/CAD", d2, "bis", 1.44),
    )
    ro = ReadStore.open(db.path)
    assert ro.fx_rate("USD", "GBP", d2) == (0.75, d1, "boc")
    assert [p.trade_date for p in ro.fx_series("USD", "GBP", d1, d2)] == [d1]


def test_export_only_dates_rates_on_which_the_currency_was_published(tmp_path: Path) -> None:
    d1, d2 = date(2026, 3, 18), date(2026, 3, 19)
    db = _db(tmp_path, _fx("EUR/USD", d1, "ecb", 1.1), _fx("USD/OMR", d1, "bis", 0.385), _fx("EUR/USD", d2, "ecb", 1.2))
    export_fx_files(ReadStore.open(db.path), tmp_path / "out")
    rates = json.loads((tmp_path / "out" / "fx-rates.json").read_text())["rates"]
    assert rates["OMR"]["date"] == d1.isoformat()
    assert rates["USD"]["date"] == d2.isoformat()


def test_points_tool_resolves_any_fx_pair_with_unit_and_order(tmp_path: Path) -> None:
    d1, d2 = date(2026, 3, 18), date(2026, 3, 19)
    db = _db(tmp_path, *(_fx(p, d, "ecb", v) for d in (d1, d2) for p, v in (("EUR/USD", 1.1), ("EUR/GBP", 0.88))))
    qs = QueryService(ReadStore.open(db.path))
    res = qs.get_points("usd/gbp", "fx_rate", limit=1, order="desc")
    assert (res["total"], res["unit"], res["points"][0]["date"]) == (2, "quote_per_base", d2.isoformat())
    rest = qs.get_points("usd/gbp", "fx_rate", limit=1, order="desc", cursor=res["next_cursor"])
    assert (rest["points"][0]["date"], rest["next_cursor"]) == (d1.isoformat(), None)
    with pytest.raises(ValidationError):
        qs.get_points("usd/gbp", "fx_rate", order="newest")


# --- "Not published yet" is not a failure -----------------------------------------------------------


def _task(name: str, sym: str, start: date, end: date, iid: str = "X") -> FetchTask:
    return FetchTask(name, (FetchTarget(iid, sym),), start, end)


def test_empty_windows_are_no_data_but_unrecognised_payloads_are_schema_errors() -> None:
    d = date(2026, 3, 20)

    def raw(payload: bytes):
        return lambda _url, **_kw: payload

    with pytest.raises(ProviderNoDataError):
        NyFedRatesSource(get_bytes=raw(b'{"refRates": []}')).fetch(_task("nyfed", "SOFR", d, d))
    with pytest.raises(ProviderNoDataError):
        BankOfCanadaSource(mode="yields", get_bytes=raw(b'{"observations": []}')).fetch(_task("boc", "10Y", d, d))
    with pytest.raises(ProviderNoDataError):
        EcbExrSource(get_bytes=raw(b"")).fetch(_task("ecb", "EUR/*", d, d))

    def not_found(_url: str, **_kw) -> bytes:
        raise ProviderUnavailableError("HTTP Error 404", status_code=404)

    with pytest.raises(ProviderNoDataError):
        BisFxSource(get_bytes=not_found).fetch(_task("bis", "USD/*", d, d))
    new_year = date(2027, 1, 1)
    with pytest.raises(ProviderNoDataError):  # no file yet for a year that has only just begun
        TreasurySource(get_bytes=not_found).fetch(_task("treasury", "UST_PAR", new_year, new_year))
    with pytest.raises(ProviderUnavailableError):  # by March a missing file is a problem
        TreasurySource(get_bytes=not_found).fetch(_task("treasury", "UST_PAR", d, d))

    with pytest.raises(ProviderNoDataError):
        parse_cboe_index_csv("DATE,CLOSE\n03/19/2026,18.5\n", "IDX:VIX", start=d, end=d)

    # A payload whose rows are no longer understood must not pass as "nothing new".
    for bad in (
        lambda: NyFedRatesSource(get_bytes=raw(b'{"refRates": [{"kind": "SOFR"}]}')).fetch(
            _task("nyfed", "SOFR", d, d)
        ),
        lambda: BankOfCanadaSource(
            mode="yields", get_bytes=raw(b'{"observations": [{"d": "2026-03-20", "RENAMED": {"v": "3.1"}}]}')
        ).fetch(_task("boc", "10Y", d, d)),
        lambda: parse_eia_spot_html("<html>redesigned</html>", "CMD:BRENT", start=d, end=d),
    ):
        with pytest.raises(ProviderSchemaError) as exc_info:
            bad()
        assert not isinstance(exc_info.value, ProviderNoDataError)


def test_mof_reads_history_file_when_the_window_predates_this_month() -> None:
    current = b"Interest Rate\nDate,1Y,10Y\n2026/3/2,1.0,2.0\n"
    history = b"Interest Rate\nDate,1Y,10Y\n1974/9/24,10.3,-\n2026/2/27,0.9,1.9\n"
    urls: list[str] = []

    def fake_get(url: str, **_kw) -> bytes:
        urls.append(url)
        return history if "historical" in url else current

    src = MofJgbSource(get_bytes=fake_get)
    batch = src.fetch(_task("mof_jgb", "10Y", date(2026, 2, 26), date(2026, 3, 3)))
    assert {(p.series_id, p.trade_date.isoformat()) for p in batch.points} == {
        ("JGB:1Y", "2026-02-27"),
        ("JGB:10Y", "2026-02-27"),
        ("JGB:1Y", "2026-03-02"),
        ("JGB:10Y", "2026-03-02"),
    }
    urls.clear()
    src.fetch(_task("mof_jgb", "10Y", date(2026, 3, 2), date(2026, 3, 3)))
    assert len(urls) == 1


def _boe_workbook(rows: list[tuple[int, float]]) -> bytes:
    import io
    import zipfile

    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    body = "".join(f"<row><c><v>{s}</v></c><c><v>{v}</v></c></row>" for s, v in rows)
    sheet = f'<worksheet {ns}><sheetData><row><c t="s"><v>0</v></c><c><v>5</v></c></row>{body}</sheetData></worksheet>'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("xl/workbook.xml", f'<workbook {ns}><sheets><sheet name="4. spot curve"/></sheets></workbook>')
        zf.writestr("xl/sharedStrings.xml", f"<sst {ns}><si><t>years:</t></si></sst>")
        zf.writestr("xl/worksheets/sheet1.xml", sheet)
    return buf.getvalue()


def test_boe_archive_fills_older_dates_and_skips_unrelated_years() -> None:
    import io
    import zipfile

    def serial(d: date) -> int:
        return (d - date(1899, 12, 30)).days

    def bundle(files: dict[str, bytes]) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for name, data in files.items():
                zf.writestr(name, data)
        return buf.getvalue()

    latest = bundle({"OIS daily data current month.xlsx": _boe_workbook([(serial(date(2026, 3, 2)), 4.0)])})
    archive = bundle(
        {
            "OIS daily data_2009 to 2015.xlsx": b"not a workbook",
            "OIS daily data_2016 to 2024.xlsx": b"not a workbook",
            "OIS daily data_2025 to present.xlsx": _boe_workbook(
                [(serial(date(2026, 2, 27)), 3.9), (serial(date(2026, 3, 2)), 9.9)]
            ),
        }
    )
    urls: list[str] = []

    def fake_get(url: str, **_kw) -> bytes:
        urls.append(url)
        return archive if "oisddata" in url else latest

    src = BoeYieldCurveSource(get_bytes=fake_get)
    batch = src.fetch(_task("boe_curves", "5Y", date(2026, 2, 20), date(2026, 3, 3)))
    assert {(p.trade_date.isoformat(), round(p.value, 4)) for p in batch.points} == {
        ("2026-02-27", 0.039),
        ("2026-03-02", 0.04),  # the current-month file wins on overlap
    }
    urls.clear()
    src.fetch(_task("boe_curves", "5Y", date(2026, 3, 2), date(2026, 3, 3)))
    assert len(urls) == 1


# --- Sync engine ------------------------------------------------------------------------------------


class _Fake:
    basis = "unadjusted"

    def __init__(self, name: str, fetch, granularity: str = "symbol_range") -> None:
        self.name = name
        self.granularity = granularity
        self._fetch = fetch

    def fetch(self, task: FetchTask) -> Batch:
        return self._fetch(task)


def _tracked(db: MarketDB, **sources: str) -> dict[str, tuple[FetchTarget, ...]]:
    insts = tuple(
        Instrument(iid.replace("__", ":"), "rate", "yield_pct", "USD", None, iid, {"sources": {src: "S"}})
        for iid, src in sources.items()
    )
    db.ingest(Batch(source="seed", instruments=insts))
    return targets_from_instruments(ReadStore.open(db.path).list_instruments())


def test_one_failing_source_does_not_discard_the_others(tmp_path: Path) -> None:
    db = MarketDB(tmp_path / "m.db")
    targets = _tracked(db, A__1="eia_spot", B__1="treasury", C__1="nyfed")

    def good(task: FetchTask) -> Batch:
        sid = task.targets[0].instrument_id
        return Batch(source="treasury", points=(Point(sid, task.end_date, "treasury", "yield_pct", 0.04),))

    def forbidden(_task: FetchTask) -> Batch:
        raise ProviderUnavailableError("HTTP Error 403: Forbidden", status_code=403)

    def nothing_new(_task: FetchTask) -> Batch:
        raise ProviderNoDataError("not yet")

    fakes = {"eia_spot": forbidden, "treasury": good, "nyfed": nothing_new}
    for workers in (1, 3):
        report = run_sync(
            db,
            targets,
            start=date(2026, 3, 9),
            end=date(2026, 3, 20),
            calendar=CAL,
            now=NOW,
            workers=workers,
            source_factory=lambda name, _cal: _Fake(name, fakes[name]),
        )
        assert report.failed_sources == ["eia_spot"]
        assert report.sources["nyfed"].not_published == 1
    ro = ReadStore.open(db.path)
    assert ro.points("B:1", "yield_pct")
    health = ro.source_health()
    assert health["eia_spot"]["consecutive_failures"] == 2
    assert health["eia_spot"]["last_error_code"] == "provider_unavailable"
    assert health["eia_spot"]["last_success_at"] is None
    assert health["nyfed"]["last_success_at"] is not None


def test_a_missing_day_does_not_block_later_days(tmp_path: Path) -> None:
    db = MarketDB(tmp_path / "m.db")
    targets = _tracked(db, SWAP_USD__5Y="dtcc_sdr")
    missing = {date(2026, 3, 9): 404, date(2026, 3, 11): 500}

    def fetch(task: FetchTask) -> Batch:
        if task.start_date in missing:
            raise ProviderUnavailableError("nope", status_code=missing[task.start_date])
        return Batch(source="dtcc_sdr", points=(Point("SWAP_USD:5Y", task.start_date, "dtcc_sdr", "yield_pct", 0.04),))

    report = run_sync(
        db,
        targets,
        start=date(2026, 3, 9),
        end=date(2026, 3, 13),
        calendar=CAL,
        now=NOW,
        source_factory=lambda name, _cal: _Fake(name, fetch, "venue_date"),
    ).sources["dtcc_sdr"]
    assert (report.points_upserted, report.not_published, report.failed_tasks) == (3, 1, 1)


@pytest.mark.parametrize(
    ("error", "calls_expected"),
    [(ProviderRateLimitError("429"), 1), (ProviderUnavailableError("down", status_code=503), 3)],
)
def test_a_dead_provider_is_not_hammered(tmp_path: Path, error: Exception, calls_expected: int) -> None:
    db = MarketDB(tmp_path / "m.db")
    targets = _tracked(db, SWAP_USD__5Y="dtcc_sdr")
    calls: list[date] = []

    def fetch(task: FetchTask) -> Batch:
        calls.append(task.start_date)
        raise error

    rep = run_sync(
        db,
        targets,
        start=date(2026, 3, 2),
        end=date(2026, 3, 13),
        calendar=CAL,
        now=NOW,
        source_factory=lambda name, _cal: _Fake(name, fetch, "venue_date"),
    ).sources["dtcc_sdr"]
    assert len(calls) == calls_expected
    assert rep.skipped_tasks == rep.tasks - calls_expected


def test_failed_backfill_is_retried_and_success_is_remembered(tmp_path: Path) -> None:
    db = MarketDB(tmp_path / "m.db")
    targets = _tracked(db, UST_PAR__10Y="treasury")
    spans: list[int] = []
    healthy = [False]

    def fetch(task: FetchTask) -> Batch:
        spans.append((task.end_date - task.start_date).days)
        if not healthy[0]:
            raise ProviderUnavailableError("down", status_code=503)
        return Batch(source="t", points=(Point("UST_PAR:10Y", task.start_date, "treasury", "yield_pct", 0.04),))

    def sync() -> None:
        run_sync(
            db,
            targets,
            start=date(2026, 3, 6),
            end=date(2026, 3, 20),
            backfill_from=date(2021, 3, 20),
            calendar=CAL,
            now=NOW,
            source_factory=lambda name, _cal: _Fake(name, fetch, "symbol_batch"),
        )

    sync()
    healthy[0] = True
    sync()
    sync()
    assert spans[0] > 1800 and spans[1] > 1800 and spans[2] <= 14


def test_series_without_a_venue_follow_their_publishers_calendar() -> None:
    """US markets close on 2027-01-18 (MLK day); the ECB publishes."""
    now = datetime(2027, 1, 20, 3, tzinfo=UTC)
    day = date(2027, 1, 18)
    tgt = (FetchTarget("FX:EUR/USD", "EUR/*"),)
    src = _Fake("ecb", None, "symbol_batch")
    assert plan_tasks(src, tgt, start=day, end=day, calendar=CAL, now=now) == []
    ecb = plan_tasks(src, tgt, start=day, end=day, calendar=CAL, now=now, fallback_mic=source_info("ecb").calendar_mic)
    assert [t.start_date for t in ecb] == [day]


def test_registry_covers_the_macro_preset() -> None:
    used = set(targets_from_instruments([c.to_instrument() for c in macro_preset_candidates()]))
    assert used <= set(SOURCE_INFO)
    for name in SOURCE_INFO:
        assert builtin_source(name, CAL).granularity in {"symbol_range", "venue_date", "symbol_batch"}


def test_cli_sync_stores_partial_results_and_exits_nonzero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db = MarketDB(tmp_path / "m.db")
    _tracked(db, A__1="eia_spot", B__1="treasury")

    def fetch(task: FetchTask) -> Batch:
        if task.source_name == "eia_spot":
            raise ProviderUnavailableError("HTTP Error 403", status_code=403)
        return Batch(source="treasury", points=(Point("B:1", task.end_date, "treasury", "yield_pct", 0.04),))

    monkeypatch.setattr(cli, "_builtin_source", lambda name, _cal: _Fake(name, fetch))
    assert cli.main(["sync", "--db", str(db.path)]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["failed_sources"] == ["eia_spot"]
    assert out["sources"]["treasury"]["points_upserted"] == 1
    assert out["sources"]["eia_spot"]["error"]["code"] == "provider_unavailable"
    assert cli.main(["sync", "--db", str(db.path), "--source", "typo"]) == 1
    capsys.readouterr()
    assert cli.main(["status", "--db", str(db.path)]) == 2
    assert json.loads(capsys.readouterr().out)["overdue_sources"] == ["eia_spot"]


# --- Health -----------------------------------------------------------------------------------------


def test_status_is_judged_by_data_age_not_by_the_last_error(tmp_path: Path) -> None:
    db = MarketDB(tmp_path / "m.db")
    targets = _tracked(db, UST_PAR__10Y="treasury", NYFED__SOFR="nyfed", JGB__10Y="mof_jgb")
    db.ingest(
        Batch(
            source="seed",
            points=(
                Point("UST_PAR:10Y", date(2026, 3, 19), "treasury", "yield_pct", 0.04),
                Point("NYFED:SOFR", date(2026, 3, 2), "nyfed", "yield_pct", 0.04),
            ),
        )
    )
    db.record_source_attempt("treasury", at=NOW, error_code="provider_unavailable", error="503")
    db.record_source_attempt("nyfed", at=NOW)
    rows = {r["source"]: r for r in source_status(ReadStore.open(db.path), targets, calendar=CAL, now=NOW)}
    assert rows["treasury"]["state"] == "ok" and rows["treasury"]["last_error"]["consecutive_failures"] == 1
    assert rows["nyfed"]["state"] == "overdue" and rows["nyfed"]["series"] == "NYFED:SOFR"
    assert rows["mof_jgb"]["state"] == "pending"  # subscribed, never attempted

    db.record_source_attempt("treasury", at=NOW)
    assert ReadStore.open(db.path).source_health()["treasury"]["consecutive_failures"] == 0


def test_one_dead_series_is_not_hidden_by_its_healthy_siblings(tmp_path: Path) -> None:
    db = MarketDB(tmp_path / "m.db")
    targets = _tracked(db, IDX__VIX="cboe", IDX__OVX="cboe")
    db.ingest(
        Batch(
            source="seed",
            bars=(
                Bar("IDX:VIX", date(2026, 3, 19), "cboe", 18.0, "unadjusted"),
                Bar("IDX:OVX", date(2026, 2, 2), "cboe", 30.0, "unadjusted"),
            ),
        )
    )
    db.record_source_attempt("cboe", at=NOW)
    (row,) = source_status(ReadStore.open(db.path), targets, calendar=CAL, now=NOW)
    assert (row["state"], row["series"], row["latest_date"]) == ("overdue", "IDX:OVX", "2026-02-02")


def test_server_status_degrades_only_when_data_is_overdue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = MarketDB(tmp_path / "m.db")
    _tracked(db, UST_PAR__10Y="treasury")
    age = [0]

    def fetch(task: FetchTask) -> Batch:
        d = task.end_date - timedelta(days=age[0])
        return Batch(source="treasury", points=(Point("UST_PAR:10Y", d, "treasury", "yield_pct", 0.04),))

    monkeypatch.setattr(mcp_app_mod, "_builtin_source", lambda name, _cal: _Fake(name, fetch, "symbol_batch"))
    syncer = mcp_app_mod.BackgroundMacroSync(db.path)
    assert syncer.status()["status"] == "ok"  # a new database is not an incident
    age[0] = 30
    syncer.sync_once()
    status = syncer.status()
    assert (status["status"], status["overdue_sources"], status["last_sync_error"]) == ("degraded", ["treasury"], None)
    age[0] = 0
    syncer.sync_once()
    assert syncer.status()["status"] == "ok"


def test_health_table_is_additive_for_databases_from_older_releases(tmp_path: Path) -> None:
    import sqlite3

    db = MarketDB(tmp_path / "m.db")
    with sqlite3.connect(db.path) as conn:
        conn.execute("DROP TABLE source_health")
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
    conn.close()
    ro = ReadStore.open(db.path)
    assert ro.source_health() == {}
    MarketDB(db.path).record_source_attempt("ecb", at=NOW)
    assert set(ro.source_health()) == {"ecb"}


def test_failed_ingest_leaves_an_audit_row(tmp_path: Path) -> None:
    import sqlite3

    db = MarketDB(tmp_path / "m.db")
    d = date(2026, 3, 19)
    mixed = (Bar("A", d, "p", 1.0, "unadjusted"), Bar("A", d - timedelta(days=1), "p", 1.0, "split_adjusted"))
    with pytest.raises(Exception, match="mixes bases"):
        db.ingest(Batch(source="t", bars=mixed))
    conn = sqlite3.connect(db.path)
    assert conn.execute("SELECT source, status FROM ingest_runs").fetchall() == [("t", "failed")]
    conn.close()


# --- Data contract ----------------------------------------------------------------------------------


def test_same_day_dividends_add_up_and_conflicts_are_rejected(tmp_path: Path) -> None:
    db = MarketDB(tmp_path / "m.db")
    d = date(2026, 3, 19)

    def div(amount: float, ccy: str = "USD") -> CorporateAction:
        return CorporateAction("X", d, "dividend", "p", amount=amount, currency=ccy)

    for _ in range(2):  # a re-run must not add them again
        db.ingest(Batch(source="t", actions=(div(1.0), div(5.0), div(5.0))))
    assert [a.amount for a in ReadStore.open(db.path).actions("X")] == [6.0]
    with pytest.raises(ValidationError, match="Conflicting dividend"):
        db.ingest(Batch(source="t", actions=(div(1.0), div(2.0, "EUR"))))


def test_yield_responses_state_their_unit(tmp_path: Path) -> None:
    d = date(2026, 3, 19)
    db = MarketDB(tmp_path / "m.db")
    cands = macro_preset_candidates()
    db.ingest(
        Batch(
            source="t",
            instruments=tuple(c.to_instrument() for c in cands),
            points=tuple(Point(f"UST_PAR:{t}", d, "treasury", "yield_pct", 0.05) for t in ("2Y", "10Y")),
        )
    )
    qs = QueryService(ReadStore.open(db.path))
    assert qs.get_yield_curve("UST_PAR", d)["unit"] == "decimal_fraction"
    assert qs.get_points("UST_PAR:10Y", "yield_pct")["unit"] == "decimal_fraction"
    units = {i["kind"]: i["price_unit"] for i in qs.list_instruments()["instruments"]}
    assert (units["rate"], units["index"], units["commodity"]) == ("yield_pct", "index", "currency")
    for query, sid in (("US 10Y", "UST_PAR:10Y"), ("us 2 year yield", "UST_PAR:2Y")):
        hit = qs.get(query)
        assert (hit["status"], hit["series_id"], hit["unit"]) == ("ok", sid, "decimal_fraction")


@pytest.mark.parametrize(
    ("query", "series_id"),
    [
        ("US 10Y", "UST_PAR:10Y"),
        ("us treasury 30y", "UST_PAR:30Y"),
        ("eur swap 10y", "SWAP_EUR:10Y"),
        ("usd 10y swap", "SWAP_USD:10Y"),
        ("USD swap", "SWAP_USD:5Y"),
        ("Japan 20Y", "JGB:20Y"),
        ("tips 10y", "UST_REAL:10Y"),
        ("sofr", "NYFED:SOFR"),
        ("3m sofr", "CME_SOFR:3M"),
        ("canada 5 year bond yield", "BOC_PAR:5Y"),
        ("us yield curve", "UST_PAR:10Y"),
        ("us", None),
        ("Brent", "CMD:BRENT"),
        ("vix", "IDX:VIX"),
        ("oil", None),  # WTI and Brent both answer to it
        ("USD", None),
        ("10y", None),
        ("LVMH", None),
    ],
)
def test_plain_english_names_keep_the_requested_tenor(query: str, series_id: str | None) -> None:
    assert resolve_alias(query) == series_id


def test_point_checks_flag_divergence_and_yield_jumps(tmp_path: Path) -> None:
    d1, d2 = date(2026, 3, 18), date(2026, 3, 19)
    db = _db(
        tmp_path,
        _fx("EUR/USD", d1, "ecb", 1.10),
        _fx("EUR/GBP", d1, "ecb", 0.88),
        _fx("USD/GBP", d1, "bis", 0.88),  # should be about 0.80
        _fx("USD/EUR", d1, "bis", 0.91),
        Point("JGB:10Y", d1, "mof_jgb", "yield_pct", 0.02),
        Point("JGB:10Y", d2, "mof_jgb", "yield_pct", 2.0),  # percent stored as a fraction
    )
    found = check_points(ReadStore.open(db.path))
    assert {(f["kind"], f["series_id"]) for f in found} == {
        ("fx_provider_divergence", "USD/GBP"),
        ("large_yield_jump", "JGB:10Y"),
    }


# --- HTTP and live lookup ---------------------------------------------------------------------------


def test_http_budget_caps_timeout_and_retries_and_errors_carry_status(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[float, str]] = []

    def failing(url: str, *, headers: dict[str, str], timeout: float, **_kw) -> bytes:
        seen.append((timeout, headers["User-Agent"]))
        raise urllib.error.HTTPError(url, 503, "busy", None, None)  # type: ignore[arg-type]

    monkeypatch.setattr(base_mod, "_open_with_validated_redirects", failing)
    monkeypatch.setattr(base_mod.time, "sleep", lambda _s: None)
    with base_mod.http_budget(timeout=2.0), pytest.raises(ProviderUnavailableError) as exc_info:
        base_mod.http_get_bytes("https://www.eia.gov/x", timeout=30.0)
    assert exc_info.value.status_code == 503
    assert [t for t, _ in seen] == [2.0]
    assert "github.com/benjamin-di/eod-market-data" in seen[0][1]
    with pytest.raises(ProviderUnavailableError):
        base_mod.http_get_bytes("https://www.eia.gov/x", timeout=30.0)
    assert [t for t, _ in seen[1:]] == [30.0] * 3


def test_lookup_budget_reaches_worker_threads_and_a_dead_host_is_asked_once(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, float]] = []

    def dead(url: str, *, timeout: float, **_kw) -> bytes:
        seen.append((url, timeout))
        raise TimeoutError("timed out")

    monkeypatch.setattr(base_mod, "_open_with_validated_redirects", dead)
    monkeypatch.setattr(base_mod.time, "sleep", lambda _s: None)
    with base_mod.http_budget(timeout=3.0):
        unreachable: set[str] = set()
        assert resolve("AAPL", unreachable=unreachable) == []
    assert "nasdaq" in unreachable
    assert {t for _, t in seen} == {3.0}
    assert sum("api.nasdaq.com" in u for u, _ in seen) == 1


def test_ambiguous_live_lookup_returns_candidates(monkeypatch: pytest.MonkeyPatch) -> None:
    def cand(iid: str, mic: str) -> Candidate:
        return Candidate(iid, "Shell", "equity", "USD", mic, ticker="SHEL", fetchable_by=("x",), sources={"x": "SHEL"})

    cands = [cand("XLON:SHEL:GBP", "XLON"), cand("XNYS:SHEL:USD", "XNYS")]
    asked: list[str] = []
    monkeypatch.setattr(mcp_app_mod, "resolve", lambda q, **_kw: asked.append(q) or cands)
    fetched: list[str] = []
    monkeypatch.setattr(
        mcp_app_mod, "_live_fetch_candidate", lambda c, _key, cache: fetched.append(c.instrument_id) or {"status": "ok"}
    )
    cache = mcp_app_mod._LiveFetchCache()
    res = mcp_app_mod._live_fetch("SHEL", cache=cache)
    assert res is not None and res["status"] == "ambiguous"
    assert [c["id"] for c in res["candidates"]] == ["XLON:SHEL:GBP", "XNYS:SHEL:USD"]
    assert mcp_app_mod._live_fetch("XNYS:SHEL:USD", cache=cache) == {"status": "ok"}
    assert fetched == ["XNYS:SHEL:USD"]
    assert asked == ["SHEL"]  # an offered candidate needs no second search
    assert mcp_app_mod._live_fetch("XNYS:SHEL:USD", cache=mcp_app_mod._LiveFetchCache()) == {"status": "ok"}
    assert asked == ["SHEL", "SHEL"]  # without that memory the id is searched by its symbol


def test_known_listing_without_a_published_close_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    cand = Candidate("XLON:ABC:GBP", "Abc", "equity", "GBP", "XLON", ticker="ABC", fetchable_by=("x",))
    monkeypatch.setattr(mcp_app_mod, "resolve", lambda _q, **_kw: [cand])
    res = mcp_app_mod._live_fetch("ABC", cache=mcp_app_mod._LiveFetchCache())
    assert res is not None and (res["status"], res["instrument_id"]) == ("no_recent_close", "XLON:ABC:GBP")


def test_a_hanging_venue_cannot_hold_up_the_others() -> None:
    import threading
    import time

    release = threading.Event()

    def slow_nasdaq(url: str, **_kw) -> bytes:
        if "nasdaq" in url:
            release.wait(10)
        return b"[]"

    unreachable: set[str] = set()
    started = time.monotonic()
    try:
        resolve("Some Company", get_bytes=slow_nasdaq, deadline=0.2, unreachable=unreachable)
    finally:
        release.set()
    assert unreachable == {"nasdaq"}
    assert time.monotonic() - started < 5


# --- Independent review findings --------------------------------------------------------------------


def _book(rows: list[tuple[str, date, str, float]], policy: tuple[str, ...] = ()) -> FxBook:
    return FxBook([(*row, True) for row in rows], policy=policy)


def test_mixed_provider_cross_follows_policy_across_pivots(tmp_path: Path) -> None:
    d = date(2026, 3, 20)
    rows = [
        ("EUR/CAD", d, "first", 1.5),
        ("CAD/JPY", d, "second", 110.0),
        ("EUR/USD", d, "third", 1.2),
        ("USD/JPY", d, "fourth", 140.0),
    ]
    found = _book(rows, ("first", "second", "third", "fourth")).rate("EUR", "JPY", d)
    assert found is not None and (found.rate, found.provider) == (165.0, "first+second (via CAD)")


def test_rate_equals_last_series_point_on_random_data() -> None:
    rng = random.Random(5432)
    days = [date(2026, 3, 1) + timedelta(days=i) for i in range(15)]
    pairs = [f"{a}/{b}" for a, b in itertools.permutations(("EUR", "JPY", "USD", "CAD"), 2)]
    for _ in range(150):
        rows = [
            (rng.choice(pairs), rng.choice(days), rng.choice("abcd"), rng.uniform(0.1, 2.0))
            for _ in range(rng.randrange(1, 35))
        ]
        policy = tuple(rng.sample("abcd", rng.randrange(5)))
        stale = rng.choice([0, 1, 2, 3, 7])
        walked = list(_book(rows, policy).walk("EUR", "JPY", max_staleness_days=stale))
        for on in days:
            last = next((v for v in reversed(walked) if v.on <= on), None)
            fresh = last if last is not None and last.obs_date >= on - timedelta(days=stale) else None
            window = [r for r in rows if on - timedelta(days=2 * stale) <= r[1] <= on]
            assert _book(window, policy).rate("EUR", "JPY", on, max_staleness_days=stale) == fresh


def test_provisional_fx_stays_provisional(tmp_path: Path) -> None:
    d = date(2026, 3, 19)
    db = _db(tmp_path, Point("EUR/JPY", d, "ecb", "fx_rate", 178.0, is_final=False), _fx("EUR/USD", d, "ecb", 1.1))
    ro = ReadStore.open(db.path)
    assert [p.is_final for p in ro.fx_series("EUR", "JPY")] == [False]
    assert [p.is_final for p in ro.fx_series("USD", "JPY")] == [False]
    assert [p.is_final for p in ro.fx_series("EUR", "USD")] == [True]


def test_dated_lookup_never_returns_a_later_observation(tmp_path: Path) -> None:
    d1, d2 = date(2026, 3, 10), date(2026, 3, 19)
    db = MarketDB(tmp_path / "m.db")
    points = [
        Point(sid, d, prov, fld, val + i / 100)
        for i, d in enumerate((d1, d2))
        for sid, prov, fld, val in (
            ("USD/JPY", "bis", "fx_rate", 150.0),
            ("UST_PAR:10Y", "treasury", "yield_pct", 0.04),
        )
    ]
    bars = tuple(Bar("IDX:VIX", d, "cboe", 18.0 + i, "unadjusted") for i, d in enumerate((d1, d2)))
    insts = tuple(c.to_instrument() for c in macro_preset_candidates())
    db.ingest(Batch(source="t", instruments=insts, points=tuple(points), bars=bars))
    qs = QueryService(ReadStore.open(db.path))
    for query in ("USD/JPY", "usdjpy", "FX:USD/JPY", "us 10y", "UST_PAR:10Y"):
        hit = qs.get(query, on="2026-03-12")
        assert (hit["status"], hit.get("obs_date") or hit.get("date")) == ("ok", d1.isoformat()), query
    assert qs.get("vix", on="2026-03-12")["bar"]["date"] == d1.isoformat()
    assert qs.get("vix")["bar"]["date"] == d2.isoformat()
    assert qs.get("UST_PAR:10Y", on="2026-03-01")["status"] == "empty"


def test_archive_is_read_when_the_only_gap_is_last_month() -> None:
    gap = date(2026, 2, 27)

    def mof(url: str, **_kw) -> bytes:
        return b"Date,10Y\n2026/2/27,1.9\n" if "historical" in url else b"Date,10Y\n2026/3/2,2.0\n"

    assert [p.trade_date for p in MofJgbSource(get_bytes=mof).fetch(_task("m", "10Y", gap, gap)).points] == [gap]

    def boe(url: str, **_kw) -> bytes:
        name, d = ("2025 to present", gap) if "oisddata" in url else ("current month", date(2026, 3, 2))
        sep = "_" if "oisddata" in url else " "
        return _zip({f"OIS daily data{sep}{name}.xlsx": _boe_workbook([((d - date(1899, 12, 30)).days, 3.9)])})

    assert [p.trade_date for p in BoeYieldCurveSource(get_bytes=boe).fetch(_task("b", "5Y", gap, gap)).points] == [gap]


def _zip(files: dict[str, bytes]) -> bytes:
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


def test_renamed_boe_archive_is_an_error_so_the_backfill_is_not_marked_done() -> None:
    serial = (date(2026, 3, 2) - date(1899, 12, 30)).days

    def boe(url: str, **_kw) -> bytes:
        name = "new workbook.xlsx" if "oisddata" in url else "OIS daily data current month.xlsx"
        return _zip({name: _boe_workbook([(serial, 4.0)])})

    with pytest.raises(ProviderSchemaError, match="no workbook"):
        BoeYieldCurveSource(get_bytes=boe).fetch(_task("b", "5Y", date(2021, 3, 2), date(2026, 3, 2)))


def test_blank_spreadsheet_cells_do_not_shift_later_maturities() -> None:
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    serial = (date(2026, 3, 2) - date(1899, 12, 30)).days
    sheet = (
        f'<worksheet {ns}><sheetData><row><c r="A1" t="s"><v>0</v></c><c r="B1"><v>5</v></c><c r="C1"><v>10</v></c></row>'
        f'<row><c r="A2"><v>{serial}</v></c><c r="C2"><v>3.9</v></c></row></sheetData></worksheet>'
    )
    book = _zip(
        {
            "xl/workbook.xml": f'<workbook {ns}><sheets><sheet name="4. spot curve"/></sheets></workbook>'.encode(),
            "xl/sharedStrings.xml": f"<sst {ns}><si><t>years:</t></si></sst>".encode(),
            "xl/worksheets/sheet1.xml": sheet.encode(),
        }
    )
    assert [(p.series_id, p.value) for p in parse_boe_curve_xlsx(book).points] == [("BOE_OIS:10Y", 0.039)]


@pytest.mark.parametrize(
    "parse",
    [
        lambda: parse_ecb_exr_csv("CURRENCY,TIME_PERIOD,OBS_VALUE\nJPY,2026-03-20,broken\n"),
        lambda: parse_bis_fx_csv("CURRENCY,TIME_PERIOD,OBS_VALUE\nJPY,2026-03-20,broken\n"),
        lambda: parse_boc_fx({"observations": [{"d": "2026-03-20", "FXUSDCAD": {"price": 1.4}}]}),
        lambda: parse_boc_fx({"observations": [{"d": "2026-03-20", "FXUSDCAD": {"v": True}}]}),
        lambda: parse_boc_yields({"observations": [{"d": "2026-03-20", "BD.CDN.10YR.DQ.YLD": {"price": 1.4}}]}),
        lambda: parse_treasury_csv("Date,TenYear\n03/20/2026,3.5"),
        lambda: parse_cme_term_sofr({"resultsStrip": [{"date": "2026-03-20", "newRates": {}}]}),
        lambda: parse_imf_sdr_tsv("Currency\tMarch 20, 2026\nU.S. dollar\tbroken"),
        lambda: parse_mof_jgb_csv("Date,10Y\n2026/3/20,broken"),
        lambda: parse_cboe_index_csv("DATE,CLOSE\n03/20/2026,broken", "IDX:VIX"),
        lambda: parse_nyfed_rates(
            {"refRates": [{"type": "SOFR", "effectiveDate": "2026-03-20", "newRate": 1.4}]}, rate_type="SOFR"
        ),
    ],
)
def test_unreadable_values_are_a_format_change_not_an_unpublished_day(parse) -> None:
    with pytest.raises(ProviderSchemaError) as exc_info:
        parse()
    assert not isinstance(exc_info.value, ProviderNoDataError)


@pytest.mark.parametrize(
    "parse",
    [
        lambda: parse_bis_fx_csv("CURRENCY,TIME_PERIOD,OBS_VALUE\nJPY,2026-03-20,NaN\n"),
        lambda: parse_boc_fx({"observations": [{"d": "2026-03-20", "FXUSDCAD": {"v": ""}}]}),
        lambda: parse_mof_jgb_csv("Date,10Y\n2026/3/20,-"),
        lambda: parse_imf_sdr_tsv("Currency\tMarch 20, 2026\nU.S. dollar\tNA"),
        lambda: parse_treasury_csv("Date,10 Yr\n03/20/2026,"),
    ],
)
def test_explicit_missing_markers_are_no_data(parse) -> None:
    with pytest.raises(ProviderNoDataError):
        parse()


def test_broken_old_files_do_not_use_up_the_attempts_for_new_days(tmp_path: Path) -> None:
    db = MarketDB(tmp_path / "m.db")
    targets = _tracked(db, SWAP_USD__5Y="dtcc_sdr")
    asked: list[date] = []

    def fetch(task: FetchTask) -> Batch:
        asked.append(task.start_date)
        if task.start_date.day <= 6:
            raise ProviderSchemaError("changed")
        return Batch(source="d", points=(Point("SWAP_USD:5Y", task.start_date, "dtcc_sdr", "yield_pct", 0.04),))

    rep = run_sync(
        db,
        targets,
        start=date(2026, 3, 2),
        end=date(2026, 3, 13),
        calendar=CAL,
        now=NOW,
        source_factory=lambda name, _cal: _Fake(name, fetch, "venue_date"),
    ).sources["dtcc_sdr"]
    assert (rep.points_upserted, rep.failed_tasks, rep.skipped_tasks) == (5, 5, 0)
    assert asked == sorted(asked, reverse=True)


def test_old_data_is_overdue_even_before_the_first_attempt(tmp_path: Path) -> None:
    db = MarketDB(tmp_path / "m.db")
    targets = _tracked(db, UST_PAR__10Y="treasury")
    db.ingest(Batch(source="t", points=(Point("UST_PAR:10Y", date(2026, 2, 2), "treasury", "yield_pct", 0.04),)))
    (row,) = source_status(ReadStore.open(db.path), targets, calendar=CAL, now=NOW)
    assert row["state"] == "overdue"


def test_live_lookup_returns_the_newest_observation_and_fx(monkeypatch: pytest.MonkeyPatch) -> None:
    """Treasury and NY Fed list the newest day first; FX instruments are stored under the bare pair."""
    today = datetime.now(UTC).date()
    new = CAL.expected_session("XNYS", today)
    old = CAL.expected_session("XNYS", new)
    by_id = {c.instrument_id: c for c in macro_preset_candidates()}
    batches = {
        "UST_PAR:10Y": Batch(
            source="t",
            points=tuple(Point("UST_PAR:10Y", d, "treasury", "yield_pct", v) for d, v in ((new, 0.045), (old, 0.046))),
        ),
        "FX:EUR/USD": Batch(source="e", points=(_fx("EUR/USD", new, "ecb", 1.1),)),
    }
    for iid, batch in batches.items():
        monkeypatch.setattr(mcp_app_mod, "resolve", lambda _q, iid=iid, **_kw: [by_id[iid]])
        monkeypatch.setattr(
            mcp_app_mod,
            "_builtin_source",
            lambda name, _cal, batch=batch: _Fake(name, lambda _task: batch, "symbol_batch"),
        )
        hit = mcp_app_mod._live_fetch(iid, cache=mcp_app_mod._LiveFetchCache())
        assert hit is not None and (hit["status"], hit["date"]) == ("ok", new.isoformat()), iid


def test_every_venue_reports_an_outage() -> None:
    def down(*_a, **_kw):
        raise ProviderUnavailableError("503", status_code=503)

    for query, venues in (("GB0000000002", {"euronext", "openfigi"}), ("ABC", {"nasdaq", "euronext", "lse"})):
        unreachable: set[str] = set()
        assert resolve(query, get_bytes=down, post_json=down, unreachable=unreachable) == []
        assert unreachable == venues


def test_exact_macro_names_resolve_without_a_search() -> None:
    def no_network(*_a, **_kw):
        raise AssertionError("network used")

    for query, iid in (("US 10Y", "UST_PAR:10Y"), ("us 2y", "UST_PAR:2Y"), ("eurusd", "FX:EUR/USD")):
        (cand,) = resolve(query, get_bytes=no_network, post_json=no_network)
        assert cand.instrument_id == iid
    assert "2Y" in resolve("us 2y", get_bytes=no_network)[0].name


def test_negative_oil_price_in_2020_does_not_look_like_a_format_change() -> None:
    row = (
        "<tr><td class='B6'>&nbsp;&nbsp;2020 Apr-20 to Apr-24</td><td class='B3'>-36.98</td><td class='B3'>8.91</td>"
        "<td class='B3'></td><td class='B3'></td><td class='B3'></td></tr>"
    )
    d = date(2026, 3, 20)
    with pytest.raises(ProviderNoDataError):
        parse_eia_spot_html(row, "CMD:WTI", start=d, end=d)
    assert [b.close for b in parse_eia_spot_html(row, "CMD:WTI").bars] == [8.91]


# --- Second review ----------------------------------------------------------------------------------


def test_lookups_before_the_first_observation_are_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A series known only by its points used to search for itself forever."""
    d = date(2026, 3, 19)
    db = MarketDB(tmp_path / "m.db")
    insts = tuple(c.to_instrument() for c in macro_preset_candidates())
    points = tuple(
        Point(sid, d, "x", fld, 0.04)
        for sid, fld in (
            ("UST_PAR:2Y", "yield_pct"),
            ("UST_PAR:10Y", "yield_pct"),
            ("SWAP_EUR:10Y", "yield_pct"),
            ("USD/CHF", "fx_rate"),
            ("USD/JPY", "fx_rate"),
        )
    )
    db.ingest(Batch(source="t", instruments=insts, points=points))
    store = ReadStore.open(db.path)
    searches: list[str] = []
    original = store.search
    monkeypatch.setattr(store, "search", lambda q, **kw: searches.append(q) or original(q, **kw))
    qs = QueryService(store)
    for query in ("UST_PAR:2Y", "us 2y", "eur swap 10y", "USD/CHF", "usdjpy", "us 10y", "FX:USD/JPY"):
        assert qs.get(query)["status"] == "ok", query
        assert qs.get(query, on="2020-01-01")["status"] == "empty", query
        assert qs.get(query, providers=["other"])["status"] == "empty", query
    assert searches == []
    assert qs.get("no such thing")["status"] == "not_tracked"


def test_unreadable_day_in_a_readable_current_file_is_an_error() -> None:
    day = date(2026, 3, 20)

    def serial(d: date) -> int:
        return (d - date(1899, 12, 30)).days

    mof = MofJgbSource(get_bytes=lambda _u, **_kw: b"Date,10Y\n2026/3/2,2.0\n2026/3/20,broken\n")
    book = _boe_workbook([(serial(date(2026, 3, 2)), 4.0), (serial(day), "broken")])  # type: ignore[list-item]
    boe = BoeYieldCurveSource(get_bytes=lambda _u, **_kw: _zip({"OIS daily data current month.xlsx": book}))
    for src in (mof, boe):
        with pytest.raises(ProviderSchemaError) as exc_info:
            src.fetch(_task(src.name, "10Y", day, day))
        assert not isinstance(exc_info.value, ProviderNoDataError)


def test_boe_archive_must_cover_every_requested_year() -> None:
    serial = (date(2026, 3, 20) - date(1899, 12, 30)).days

    def boe(url: str, **_kw) -> bytes:
        if "oisddata" not in url:
            return _zip({"OIS daily data current month.xlsx": _boe_workbook([(serial, 4.0)])})
        return _zip(
            {
                "OIS daily data_2005 to 2015.xlsx": b"",
                "OIS daily data_2016 to 2024.xlsx": _boe_workbook([(45000, 3.0)]),
                "OIS daily data_2025_onwards.xlsx": b"",
            }
        )

    with pytest.raises(ProviderSchemaError, match=r"\[2025, 2026\]"):
        BoeYieldCurveSource(get_bytes=boe).fetch(_task("b", "5Y", date(2021, 3, 20), date(2026, 3, 20)))


def test_boe_archive_need_not_cover_a_year_the_current_file_already_holds() -> None:
    """In January the archive can still end at last year while the current-month file has the new one."""

    def serial(d: date) -> int:
        return (d - date(1899, 12, 30)).days

    def boe(url: str, **_kw) -> bytes:
        if "oisddata" not in url:
            return _zip({"OIS daily data current month.xlsx": _boe_workbook([(serial(date(2027, 1, 4)), 4.0)])})
        return _zip({"OIS daily data_2025 to 2026.xlsx": _boe_workbook([(serial(date(2026, 12, 31)), 3.9)])})

    batch = BoeYieldCurveSource(get_bytes=boe).fetch(_task("b", "5Y", date(2026, 12, 30), date(2027, 1, 5)))
    assert {(p.trade_date, round(p.value, 4)) for p in batch.points} == {
        (date(2026, 12, 31), 0.039),
        (date(2027, 1, 4), 0.04),
    }


@pytest.mark.parametrize("term", ["  ", 3, None])
def test_cme_fixing_without_a_usable_term_is_rejected(term: object) -> None:
    def strip(*fixings: dict) -> dict:
        return {"resultsStrip": [{"date": "2026-03-20", "rates": {"sofrRatesFixing": list(fixings)}}]}

    bad = {"term": term, "price": "4.3"}
    with pytest.raises(ProviderSchemaError) as exc_info:
        parse_cme_term_sofr(strip(bad))
    assert not isinstance(exc_info.value, ProviderNoDataError)
    assert [p.series_id for p in parse_cme_term_sofr(strip(bad, {"term": " 3m ", "price": "4.3"})).points] == [
        "CME_SOFR:3M"
    ]


@pytest.mark.parametrize(
    "row",
    [
        {"rates": {}},
        {"rates": {"termFixings": [{"term": "3M", "price": "4.3"}]}},
        {"rates": {"sofrRatesFixing": [{"term": "3M", "rate": "4.3"}]}},
    ],
)
def test_renamed_cme_fields_are_a_format_change(row: dict) -> None:
    with pytest.raises(ProviderSchemaError) as exc_info:
        parse_cme_term_sofr({"resultsStrip": [{"date": "2026-03-20", **row}]})
    assert not isinstance(exc_info.value, ProviderNoDataError)


@pytest.mark.parametrize("bad", ["1.41", {"v": "broken"}, {"v": "0"}, {"v": True}, {"value": "1.4"}])
def test_unexpected_bank_of_canada_entries_are_a_format_change(bad: object) -> None:
    d = date(2026, 3, 20)
    for parse, key in ((parse_boc_fx, "FXUSDCAD"), (parse_boc_bcpi, "W.BCPI")):
        payload = {"observations": [{"d": "2026-03-10", key: {"v": "1.4"}}, {"d": "2026-03-20", key: bad}]}
        with pytest.raises(ProviderSchemaError) as exc_info:
            parse(payload, start=d, end=d)
        assert not isinstance(exc_info.value, ProviderNoDataError)


def test_throttled_venues_and_lse_enrichment_failures_are_reported() -> None:
    def throttled(*_a, **_kw):
        raise ProviderRateLimitError("429")

    unreachable: set[str] = set()
    assert resolve("GB0000000002", get_bytes=throttled, post_json=throttled, unreachable=unreachable) == []
    assert unreachable == {"euronext", "openfigi"} or unreachable == {"euronext", "openfigi", "lse"}

    def lse_down(url: str, **_kw) -> bytes:
        if "londonstockexchange" in url:
            raise ProviderUnavailableError("503", status_code=503)
        return b"[]"

    unreachable = set()
    figi = [{"data": [{"exchCode": "LN", "ticker": "ABC", "name": "ABC PLC", "securityType": "Common Stock"}]}]
    assert resolve("GB0000000002", get_bytes=lse_down, post_json=lambda *_a: figi, unreachable=unreachable) == []
    assert unreachable == {"lse"}


def test_very_old_data_and_mixed_targets_are_overdue(tmp_path: Path) -> None:
    db = MarketDB(tmp_path / "m.db")
    targets = _tracked(db, UST_PAR__10Y="treasury", CMD__WTI="eia_spot", CMD__BRENT="eia_spot")
    db.ingest(
        Batch(
            source="t",
            points=(Point("UST_PAR:10Y", date(2004, 10, 1), "treasury", "yield_pct", 0.04),),
            bars=(Bar("CMD:WTI", date(2026, 2, 2), "eia_spot", 70.0, "unadjusted"),),
        )
    )
    rows = {r["source"]: r for r in source_status(ReadStore.open(db.path), targets, calendar=CAL, now=NOW)}
    assert (rows["treasury"]["state"], rows["treasury"]["latest_date"]) == ("overdue", "2004-10-01")
    assert (rows["eia_spot"]["state"], rows["eia_spot"]["series"]) == ("overdue", "CMD:WTI")
