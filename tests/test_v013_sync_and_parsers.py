"""Synthetic offline regression tests for v0.13.0 Slice 3 (sync, planner, quality, parsers, XLSX)."""

from __future__ import annotations

import io
import json
import zipfile
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from eod_market_data import (
    Bar,
    Batch,
    Instrument,
    MarketDB,
    Point,
    ProviderNoDataError,
    ProviderSchemaError,
    ReadStore,
)
from eod_market_data.calendars import WeekdaySessionCalendar
from eod_market_data.quality import check_db
from eod_market_data.sources import (
    FetchTarget,
    FetchTask,
    RateLimiter,
    TwelveDataEquitySource,
    parse_aix_historical,
    parse_alphavantage_daily,
    parse_athex_chart_api,
    parse_boe_curve_xlsx,
    parse_twelvedata_bars,
    parse_twelvedata_fx,
    parse_worldbank_cmo_xlsx,
    plan_tasks,
)
from eod_market_data.sources.registry import SOURCE_INFO
from eod_market_data.sync import run_sync

CAL = WeekdaySessionCalendar()
NOW = datetime(2026, 3, 20, 22, 0, tzinfo=UTC)  # Friday after US/EU close


class _FakeSource:
    basis = "unadjusted"

    def __init__(self, name: str, fetch_fn, granularity: str = "symbol_batch") -> None:
        self.name = name
        self._fetch_fn = fetch_fn
        self.granularity = granularity

    def fetch(self, task: FetchTask) -> Batch:
        return self._fetch_fn(task)


def test_sync_empty_batch_does_not_advance_backfilled_from(tmp_path: Path) -> None:
    """A 0-row Batch during backfill must not mark backfilled_from; a non-empty batch must."""
    db = MarketDB(tmp_path / "market.db")
    target = FetchTarget("SYN:RATE", "SYN_RATE")
    backfill_start = date(2025, 1, 2)

    # First run: provider returns an empty Batch (0 bars, 0 points).
    rep_empty = run_sync(
        db,
        {"treasury": (target,)},
        start=date(2026, 3, 16),
        end=date(2026, 3, 20),
        calendar=CAL,
        now=NOW,
        backfill_from=backfill_start,
        source_factory=lambda name, _cal: _FakeSource(name, lambda _task: Batch(source=name)),
    )
    assert rep_empty.sources["treasury"].ok
    assert rep_empty.sources["treasury"].backfilled_from is None
    health_after_empty = ReadStore.open(db.path).source_health().get("treasury") or {}
    assert health_after_empty.get("backfilled_from") is None

    # Second run: provider returns a non-empty Batch -> backfilled_from advances.
    rep_nonempty = run_sync(
        db,
        {"treasury": (target,)},
        start=date(2026, 3, 16),
        end=date(2026, 3, 20),
        calendar=CAL,
        now=NOW,
        backfill_from=backfill_start,
        source_factory=lambda name, _cal: _FakeSource(
            name,
            lambda _task: Batch(
                source=name,
                points=(Point("SYN:RATE", date(2026, 3, 19), "treasury", "yield_pct", 0.041),),
            ),
        ),
    )
    assert rep_nonempty.sources["treasury"].ok
    assert rep_nonempty.sources["treasury"].backfilled_from == backfill_start
    health_after_fill = ReadStore.open(db.path).source_health().get("treasury") or {}
    assert health_after_fill.get("backfilled_from") == backfill_start.isoformat()


def test_twelvedata_equity_second_sync_plans_zero_redundant_tasks(tmp_path: Path) -> None:
    """TwelveDataEquitySource bars stored under provider='twelvedata' must be seen by plan_tasks."""
    db = MarketDB(tmp_path / "market.db")
    inst = Instrument("XNAS:SYN:USD", "equity", "currency", "USD", "XNAS", "Synthetic Equity")
    db.ingest(Batch(source="seed", instruments=(inst,)))

    payload = json.dumps(
        {
            "status": "ok",
            "values": [
                {"datetime": "2026-03-18", "open": "100", "high": "102", "low": "99", "close": "101", "volume": "500"},
                {"datetime": "2026-03-19", "open": "101", "high": "103", "low": "100", "close": "102", "volume": "600"},
            ],
        }
    ).encode()
    tok = "synthetic-td-fixture"
    src = TwelveDataEquitySource(
        api_key=tok,
        limiter=RateLimiter(100, 1.0),
        get_bytes=lambda _url, **_kw: payload,
    )
    tgt = FetchTarget("XNAS:SYN:USD", "SYN", "XNAS", "USD")
    start, end = date(2026, 3, 18), date(2026, 3, 19)

    first_tasks = plan_tasks(src, (tgt,), start=start, end=end, store=ReadStore.open(db.path), calendar=CAL, now=NOW)
    assert len(first_tasks) == 1
    db.ingest(src.fetch(first_tasks[0]))

    second_tasks = plan_tasks(src, (tgt,), start=start, end=end, store=ReadStore.open(db.path), calendar=CAL, now=NOW)
    assert second_tasks == []


def test_hkma_source_info_marks_has_history_false() -> None:
    assert SOURCE_INFO["hkma_fx"].has_history is False
    assert SOURCE_INFO["hkma_hibor"].has_history is False


def test_quality_check_db_honors_source_publication_lag(tmp_path: Path) -> None:
    """boe_ois allows 5 sessions behind: 4 sessions behind is ok, 6 sessions behind is stale_series."""
    as_of = date(2026, 3, 20)  # Friday -> expected_session is Thu 2026-03-19

    # 4 sessions behind Thu Mar 19 -> latest = Fri Mar 13 (missing: Mon 16, Tue 17, Wed 18, Thu 19)
    db_ok = MarketDB(tmp_path / "ok.db")
    db_ok.ingest(
        Batch(
            source="seed",
            instruments=(Instrument("BOE_OIS:5Y", kind="rate", currency="GBP"),),
            points=(Point("BOE_OIS:5Y", date(2026, 3, 13), "boe_ois", "yield_pct", 0.042),),
        )
    )
    rep_ok = check_db(ReadStore.open(db_ok.path), calendar=CAL, as_of=as_of)
    assert [f for f in rep_ok["findings"] if f["kind"] == "stale_series"] == []

    # Same check with provider="boe_curves" (actual emitted provider name of BoeYieldCurveSource)
    db_curves_ok = MarketDB(tmp_path / "curves_ok.db")
    db_curves_ok.ingest(
        Batch(
            source="seed",
            instruments=(Instrument("BOE_OIS:5Y", kind="rate", currency="GBP"),),
            points=(Point("BOE_OIS:5Y", date(2026, 3, 13), "boe_curves", "yield_pct", 0.042),),
        )
    )
    rep_curves_ok = check_db(ReadStore.open(db_curves_ok.path), calendar=CAL, as_of=as_of)
    assert [f for f in rep_curves_ok["findings"] if f["kind"] == "stale_series"] == []

    # 6 sessions behind Thu Mar 19 -> latest = Wed Mar 11 (missing: Thu 12, Fri 13, Mon 16, Tue 17, Wed 18, Thu 19)
    db_stale = MarketDB(tmp_path / "stale.db")
    db_stale.ingest(
        Batch(
            source="seed",
            instruments=(Instrument("BOE_OIS:5Y", kind="rate", currency="GBP"),),
            points=(Point("BOE_OIS:5Y", date(2026, 3, 11), "boe_ois", "yield_pct", 0.042),),
        )
    )
    rep_stale = check_db(ReadStore.open(db_stale.path), calendar=CAL, as_of=as_of)
    stale_findings = [f for f in rep_stale["findings"] if f["kind"] == "stale_series"]
    assert len(stale_findings) == 1
    assert stale_findings[0] == {
        "kind": "stale_series",
        "severity": "warn",
        "instrument_id": "BOE_OIS:5Y",
        "latest_date": "2026-03-11",
        "expected_date": "2026-03-19",
        "mic": None,
    }

    # Bar-based lagging source: eia_spot allows 10 sessions behind (8 behind -> ok, 11 behind -> stale)
    db_eia = MarketDB(tmp_path / "eia.db")
    db_eia.ingest(
        Batch(
            source="seed",
            instruments=(Instrument("CMD:SYN_OIL", kind="commodity", currency="USD"),),
            bars=(Bar("CMD:SYN_OIL", date(2026, 3, 9), "eia_spot", close=72.5, basis="unadjusted"),),
        )
    )
    rep_eia = check_db(ReadStore.open(db_eia.path), calendar=CAL, as_of=as_of)
    assert [f for f in rep_eia["findings"] if f["kind"] == "stale_series"] == []


def test_athex_aix_alphavantage_twelvedata_parser_hygiene() -> None:
    d_in = date(2026, 9, 14)
    d_out = date(2026, 9, 10)

    # 1. ATHEX: missing volume/OHLC -> None; empty window -> NoData; renamed rows -> SchemaError
    athex_batch = parse_athex_chart_api(
        [["2026-09-14T17:15:00+03:00", 9.70]],
        instrument_id="XATH:SYN:EUR",
        start=d_in,
        end=d_in,
    )
    assert athex_batch.bars[0].volume is None
    assert athex_batch.bars[0].open is None
    assert athex_batch.bars[0].high is None
    assert athex_batch.bars[0].low is None

    with pytest.raises(ProviderNoDataError):
        parse_athex_chart_api(
            [["2026-09-10T17:15:00+03:00", 9.50]],
            instrument_id="XATH:SYN:EUR",
            start=d_in,
            end=d_in,
        )
    with pytest.raises(ProviderSchemaError) as exc_athex:
        parse_athex_chart_api(
            [{"ts": "2026-09-14", "px": 9.70}],
            instrument_id="XATH:SYN:EUR",
            start=d_in,
            end=d_in,
        )
    assert not isinstance(exc_athex.value, ProviderNoDataError)

    # 2. AIX: missing volume/OHLC -> None; empty window -> NoData; renamed rows -> SchemaError
    aix_batch = parse_aix_historical(
        [{"date": "2026-09-14T00:00:00Z", "closingPrice": 12.5}],
        instrument_id="AIXK:SYN:USD",
        start=d_in,
        end=d_in,
    )
    assert aix_batch.bars[0].volume is None
    assert aix_batch.bars[0].open is None
    assert aix_batch.bars[0].high is None
    assert aix_batch.bars[0].low is None

    with pytest.raises(ProviderNoDataError):
        parse_aix_historical(
            [{"date": "2026-09-10T00:00:00Z", "closingPrice": 12.5}],
            instrument_id="AIXK:SYN:USD",
            start=d_in,
            end=d_in,
        )
    with pytest.raises(ProviderSchemaError) as exc_aix:
        parse_aix_historical(
            [{"tradeDate": "2026-09-14", "lastPrice": 12.5}],
            instrument_id="AIXK:SYN:USD",
            start=d_in,
            end=d_in,
        )
    assert not isinstance(exc_aix.value, ProviderNoDataError)

    # 3. Alpha Vantage: missing volume/OHLC -> None; empty window -> NoData; renamed rows -> SchemaError
    av_batch = parse_alphavantage_daily(
        {"Time Series (Daily)": {"2026-09-14": {"4. close": "10.5"}}},
        instrument_id="XLON:SYN:GBP",
        start=d_in,
        end=d_in,
    )
    assert av_batch.bars[0].volume is None
    assert av_batch.bars[0].open is None
    assert av_batch.bars[0].high is None
    assert av_batch.bars[0].low is None

    with pytest.raises(ProviderNoDataError):
        parse_alphavantage_daily(
            {"Time Series (Daily)": {"2026-09-10": {"4. close": "10.5"}}},
            instrument_id="XLON:SYN:GBP",
            start=d_in,
            end=d_in,
        )
    with pytest.raises(ProviderSchemaError) as exc_av:
        parse_alphavantage_daily(
            {"Time Series (Daily)": {"2026-09-14": {"close_price": "10.5"}}},
            instrument_id="XLON:SYN:GBP",
            start=d_in,
            end=d_in,
        )
    assert not isinstance(exc_av.value, ProviderNoDataError)

    # 4. TwelveData bars & FX: empty window -> NoData; renamed rows -> SchemaError
    with pytest.raises(ProviderNoDataError):
        parse_twelvedata_bars(
            {"status": "ok", "values": [{"datetime": d_out.isoformat(), "close": "100.0"}]},
            instrument_id="XNAS:SYN:USD",
            start=d_in,
            end=d_in,
        )
    with pytest.raises(ProviderSchemaError) as exc_td_bars:
        parse_twelvedata_bars(
            {"status": "ok", "values": [{"ts": d_in.isoformat(), "px": "100.0"}]},
            instrument_id="XNAS:SYN:USD",
            start=d_in,
            end=d_in,
        )
    assert not isinstance(exc_td_bars.value, ProviderNoDataError)

    with pytest.raises(ProviderNoDataError):
        parse_twelvedata_fx(
            {"status": "ok", "values": [{"datetime": d_out.isoformat(), "close": "1.10"}]},
            series_id="EUR/USD",
            start=d_in,
            end=d_in,
        )
    with pytest.raises(ProviderSchemaError) as exc_td_fx:
        parse_twelvedata_fx(
            {"status": "ok", "values": [{"ts": d_in.isoformat(), "rate": "1.10"}]},
            series_id="EUR/USD",
            start=d_in,
            end=d_in,
        )
    assert not isinstance(exc_td_fx.value, ProviderNoDataError)


def _build_xlsx(
    *,
    sheet_name: str,
    rel_target: str,
    zip_sheet_path: str,
    shared_strings: list[str],
    sheet_rows_xml: str,
) -> bytes:
    ns_main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    ns_rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    ns_pkg = "http://schemas.openxmlformats.org/package/2006/relationships"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "xl/workbook.xml",
            f'<?xml version="1.0" encoding="UTF-8"?>'
            f'<workbook xmlns="{ns_main}" xmlns:r="{ns_rel}">'
            f'<sheets><sheet name="{sheet_name}" sheetId="1" r:id="rId1"/></sheets></workbook>',
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            f'<?xml version="1.0" encoding="UTF-8"?>'
            f'<Relationships xmlns="{ns_pkg}">'
            f'<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="{rel_target}"/></Relationships>',
        )
        sst_items = "".join(f"<si><t>{s}</t></si>" for s in shared_strings)
        zf.writestr(
            "xl/sharedStrings.xml",
            f'<?xml version="1.0" encoding="UTF-8"?><sst xmlns="{ns_main}">{sst_items}</sst>',
        )
        zf.writestr(
            zip_sheet_path,
            f'<?xml version="1.0" encoding="UTF-8"?><worksheet xmlns="{ns_main}"><sheetData>'
            f"{sheet_rows_xml}</sheetData></worksheet>",
        )
    return buf.getvalue()


def test_xlsx_helper_resolves_non_sequential_rels_and_bounds_checks_shared_strings() -> None:
    from eod_market_data.sources._xlsx import read_xlsx_sheet_maps, read_xlsx_sheet_rows

    # Relative non-sequential target: rId1 -> worksheets/sheet9.xml
    serial = (date(2026, 12, 1) - date(1899, 12, 30)).days
    boe_xlsx = _build_xlsx(
        sheet_name="4. spot curve",
        rel_target="worksheets/sheet9.xml",
        zip_sheet_path="xl/worksheets/sheet9.xml",
        shared_strings=["years:"],
        sheet_rows_xml=(
            '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1"><v>5</v></c></row>'
            f'<row r="2"><c r="A2"><v>{serial}</v></c><c r="B2"><v>4.25</v></c></row>'
        ),
    )
    rows = read_xlsx_sheet_rows(boe_xlsx, "4. spot curve")
    assert rows[0] == ["years:", "5"]
    boe_batch = parse_boe_curve_xlsx(boe_xlsx, sheet_name="4. spot curve", curve_id="BOE_OIS")
    assert len(boe_batch.points) == 1
    assert boe_batch.points[0].series_id == "BOE_OIS:5Y"
    assert boe_batch.points[0].value == pytest.approx(0.0425)

    # Leading-slash absolute target: rId1 -> /xl/worksheets/sheet7.xml
    wb_xlsx = _build_xlsx(
        sheet_name="Monthly Prices",
        rel_target="/xl/worksheets/sheet7.xml",
        zip_sheet_path="xl/worksheets/sheet7.xml",
        shared_strings=["Crude oil, Brent", "2026M10"],
        sheet_rows_xml=(
            '<row r="5"><c r="C5" t="s"><v>0</v></c></row>'
            '<row r="7"><c r="A7" t="s"><v>1</v></c><c r="C7"><v>88.5</v></c></row>'
        ),
    )
    maps = read_xlsx_sheet_maps(wb_xlsx, "Monthly Prices")
    assert maps[0]["C"] == "Crude oil, Brent"
    wb_batch = parse_worldbank_cmo_xlsx(
        wb_xlsx,
        (FetchTarget("CMD:SYN_BRENT", "Crude oil, Brent"),),
    )
    assert len(wb_batch.bars) == 1
    assert wb_batch.bars[0].close == pytest.approx(88.5)

    # Out-of-range shared string index must raise ProviderSchemaError (never IndexError)
    bad_sst_xlsx = _build_xlsx(
        sheet_name="4. spot curve",
        rel_target="worksheets/sheet9.xml",
        zip_sheet_path="xl/worksheets/sheet9.xml",
        shared_strings=["years:"],
        sheet_rows_xml='<row r="1"><c r="A1" t="s"><v>99</v></c></row>',
    )
    with pytest.raises(ProviderSchemaError):
        read_xlsx_sheet_rows(bad_sst_xlsx, "4. spot curve")
    with pytest.raises(ProviderSchemaError):
        read_xlsx_sheet_maps(bad_sst_xlsx, "4. spot curve")
