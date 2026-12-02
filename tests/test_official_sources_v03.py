"""Synthetic offline contract tests for v0.3.0 Tier 1 + Tier 2 official sources (stocks, bonds, futures, fx, rates)."""

from __future__ import annotations

import unittest
from datetime import UTC, date, datetime
from types import SimpleNamespace

from eod_market_data.calendars import WeekdaySessionCalendar
from eod_market_data.models import ProviderSchemaError, ValidationError
from eod_market_data.sources import (
    B3CotahistSource,
    BankOfCanadaSource,
    CboeIndexSource,
    CentralBankSeriesSource,
    FetchTarget,
    FetchTask,
    HkexFuturesSource,
    IndiaUdiffSource,
    NyFedRatesSource,
    TaifexSource,
    TwseSource,
    parse_b3_cotahist,
    parse_boc_fx,
    parse_boc_yields,
    parse_cboe_index_csv,
    parse_euronext_csv,
    parse_hkex_futures_report,
    parse_india_udiff_csv,
    parse_nyfed_rates,
    parse_taifex_futures_csv,
    parse_twse_day_all_csv,
)
from eod_market_data.sources.base import unzip_single_text


class OfficialSourcesV03Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.cal = WeekdaySessionCalendar()
        self.now = datetime(2026, 12, 2, 0, 0, tzinfo=UTC)

    def test_euronext_bond_pct_of_par_into_points(self):
        csv_text = (
            '\ufeff"Historical Data"\n'
            '"From 2026-11-24 to 2026-12-01"\n'
            "FR0000000099\n"
            'Date;Open;High;Low;Last;Close;"Number of Shares";"Number of Trades";Turnover;vwap\n'
            "01/12/2026;95.20;95.40;95.10;95.27;95.27;10000;5;9527;95.27\n"
        )
        batch = parse_euronext_csv(
            csv_text,
            "XPAR:OATDEMO",
            isin="FR0000000099",
            mic="XPAR",
            start=date(2026, 12, 1),
            end=date(2026, 12, 1),
            price_unit="pct_of_par",
            calendar=self.cal,
            now=self.now,
        )
        self.assertEqual(len(batch.bars), 0)
        self.assertEqual(len(batch.points), 1)
        self.assertEqual(batch.points[0].field, "clean_price_pct")
        self.assertAlmostEqual(batch.points[0].value, 95.27)

    def test_nyfed_sofr_and_boc_fx_yields(self):
        ny = parse_nyfed_rates(
            {"refRates": [{"effectiveDate": "2026-11-30", "type": "SOFR", "percentRate": 4.03}]},
            rate_type="SOFR",
        )
        self.assertEqual(ny.points[0].series_id, "NYFED:SOFR")
        self.assertAlmostEqual(ny.points[0].value, 0.0403)

        boc_fx = parse_boc_fx(
            {"observations": [{"d": "2026-11-30", "FXUSDCAD": {"v": "1.3950"}, "FXEURCAD": {"v": "1.5120"}}]},
            currencies={"USD"},
        )
        self.assertEqual(len(boc_fx.points), 1)
        self.assertEqual(boc_fx.points[0].series_id, "USD/CAD")
        self.assertAlmostEqual(boc_fx.points[0].value, 1.395)

        boc_y = parse_boc_yields(
            {"observations": [{"d": "2026-11-30", "BD.CDN.10YR.DQ.YLD": {"v": "3.42"}}]},
        )
        self.assertEqual(boc_y.points[0].series_id, "BOC_PAR:10Y")
        self.assertAlmostEqual(boc_y.points[0].value, 0.0342)

    def test_centralbank_generic_series_and_cboe_vix(self):
        class _FakeSvc:
            def get_series(self, key: str, *, start: str, end: str):
                return SimpleNamespace(observations=[{"date": "2026-11-30", "value": 2.45}])

        cb = CentralBankSeriesSource(service=_FakeSvc())
        batch = cb.fetch(
            FetchTask(
                "centralbank",
                (FetchTarget("ECB_AAA:10Y", "ecb:YC:B.U2.EUR.4F.G_N_A.SV_C_YM.SR_10Y", config={"field": "yield_pct"}),),
                date(2026, 11, 1),
                date(2026, 11, 30),
            )
        )
        self.assertEqual(batch.points[0].provider, "ecb")
        self.assertAlmostEqual(batch.points[0].value, 0.0245)

        vix_csv = "DATE,OPEN,HIGH,LOW,CLOSE\n11/27/2026,16.50,17.20,16.10,16.85\n"
        vix = parse_cboe_index_csv(vix_csv, "IDX:VIX", start=date(2026, 11, 27), end=date(2026, 11, 27))
        self.assertAlmostEqual(vix.bars[0].close, 16.85)

    def test_india_udiff_cm_and_fo_bulk(self):
        cm_csv = (
            "TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,XpryDt,OpnPric,HghPric,LwPric,ClsPric,SttlmPric,TtlTradgVol\n"
            "2026-11-27,2026-11-27,CM,NSE,STK,1,INE000000001,ACME,EQ,,100.00,105.00,99.00,104.50,104.50,50000\n"
        )
        cm = parse_india_udiff_csv(
            cm_csv,
            (FetchTarget("XNSE:ACME", "ACME", config={"isin": "INE000000001"}),),
            date(2026, 11, 27),
            provider="nse_cm",
            segment="CM",
        )
        self.assertAlmostEqual(cm.bars[0].close, 104.50)

        fo_csv = (
            "TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,XpryDt,OpnPric,HghPric,LwPric,ClsPric,SttlmPric,TtlTradgVol\n"
            "2026-11-27,2026-11-27,FO,NSE,IDF,2,,NIFTY,,2026-12-29,24100.00,24250.00,24050.00,24200.00,24210.00,12000\n"
        )
        fo = parse_india_udiff_csv(
            fo_csv,
            (FetchTarget("XNSE:NIFTY-202612", "NIFTY", config={"expiry": "2026-12-29"}),),
            date(2026, 11, 27),
            provider="nse_fo",
            segment="FO",
        )
        self.assertAlmostEqual(fo.bars[0].close, 24210.0)

    def test_b3_cotahist_twse_taifex_and_hkex_futures(self):
        # Construct valid 245-char B3 COTAHIST type-01 record (0-based offsets per B3 spec)
        rec = (
            "01"  # 0:2 TIPREG
            + "20261127"  # 2:10 DATE
            + "02"  # 10:12 CODBDI
            + "ACME3       "  # 12:24 CODNEG (12)
            + "010"  # 24:27 TPMERC (3)
            + "ACME SA     "  # 27:39 NOMRES (12)
            + "ON        "  # 39:49 ESPECI (10)
            + "   "  # 49:52 PRAZOT (3)
            + "R$  "  # 52:56 MODREF (4)
            + f"{11355:013d}"  # 56:69 PREABE 113.55
            + f"{11500:013d}"  # 69:82 PREMAX 115.00
            + f"{11100:013d}"  # 82:95 PREMIN 111.00
            + f"{11300:013d}"  # 95:108 PREMED
            + f"{11425:013d}"  # 108:121 PREULT 114.25
            + "0" * 31  # 121:152
            + f"{25000:018d}"  # 152:170 QUATOT
            + "0" * 40  # 170:210
            + f"{1:07d}"  # 210:217 FATCOT=1
            + "0" * 13  # 217:230
            + "BRACMEACNOR0"  # 230:242 CODISI
            + "000"  # 242:245
        )
        b3 = parse_b3_cotahist(
            rec,
            (FetchTarget("BVMF:ACME3", "ACME3", config={"isin": "BRACMEACNOR0"}),),
            date(2026, 11, 27),
        )
        self.assertAlmostEqual(b3.bars[0].close, 114.25)
        self.assertEqual(b3.bars[0].volume, 25000.0)

        twse_csv = '日期,證券代號,證券名稱,成交股數,成交金額,開盤價,最高價,最低價,收盤價\n"1151127","2330","DEMO","10000","1000000","990.0","1010.0","985.0","1005.0"\n'
        twse = parse_twse_day_all_csv(twse_csv, (FetchTarget("XTAI:2330", "2330"),), date(2026, 11, 27))
        self.assertAlmostEqual(twse.bars[0].close, 1005.0)

        taifex_csv = (
            "交易日期,契約,到期月份(週別),開盤價,最高價,最低價,收盤價,成交量,結算價,交易時段\n"
            "2026/11/27,TX,202612  ,39525,39652,39050,39363,59337,39350,一般\n"
        )
        tx = parse_taifex_futures_csv(
            taifex_csv,
            (FetchTarget("XTAF:TX-202612", "TX", config={"expiry": "202612"}),),
            date(2026, 11, 27),
        )
        self.assertAlmostEqual(tx.bars[0].close, 39350.0)

        hk_fut_html = (
            "<TITLE>HANG SENG INDEX FUTURES DAILY MARKET REPORT</TITLE>\n"
            "Trading Day of the Exchange: 27 NOV 2026 (Final)\n"
            "  DEC-26   22,214  22,247  22,124  22,137   7,294  |  22,120  22,787  22,118  90,160   22,695     +490  |\n"
        )
        hkf = parse_hkex_futures_report(
            hk_fut_html,
            (FetchTarget("XHKF:HSIF-DEC26", "DEC-26"),),
            date(2026, 11, 27),
        )
        self.assertAlmostEqual(hkf.bars[0].close, 22695.0)
        self.assertEqual(hkf.bars[0].volume, 90160.0)

        # Wrong date in HKEX futures report fails closed
        with self.assertRaisesRegex(ProviderSchemaError, "report date"):
            parse_hkex_futures_report(hk_fut_html, (FetchTarget("XHKF:HSIF-DEC26", "DEC-26"),), date(2026, 11, 26))

        with self.assertRaises(ProviderSchemaError):
            parse_hkex_futures_report("INVALID", (FetchTarget("XHKF:HSIF-DEC26", "DEC-26"),), date(2026, 11, 27))

        # Verify protocol attributes on all new source classes
        for obj in (
            NyFedRatesSource(),
            BankOfCanadaSource(),
            CboeIndexSource(),
            IndiaUdiffSource(),
            B3CotahistSource(),
            TwseSource(),
            TaifexSource(),
            HkexFuturesSource(),
            CentralBankSeriesSource(),
        ):
            self.assertTrue(obj.name)
            self.assertEqual(obj.basis, "unadjusted")
            self.assertIn(obj.granularity, {"symbol_range", "venue_date", "symbol_batch"})

    def test_p1_regressions_zip_isin_fatcot_boc_and_taifex_mtx(self):
        # P1-1: Invalid ZIP raises ProviderSchemaError (never raw BadZipFile)
        with self.assertRaises(ProviderSchemaError):
            unzip_single_text(b"<html>WAF blocked</html>")

        # P1-2: India CM prefers EQ over BL for same ISIN, and strict ISIN never falls back to ticker
        cm_csv = (
            "TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,XpryDt,OpnPric,HghPric,LwPric,ClsPric,SttlmPric,TtlTradgVol\n"
            "2026-11-27,2026-11-27,CM,NSE,STK,1,INE000000001,ACME,BL,,90.00,91.00,89.00,90.50,90.50,10\n"
            "2026-11-27,2026-11-27,CM,NSE,STK,1,INE000000001,ACME,EQ,,100.00,105.00,99.00,104.50,104.50,50000\n"
        )
        cm = parse_india_udiff_csv(
            cm_csv,
            (FetchTarget("XNSE:ACME", "ACME", config={"isin": "INE000000001"}),),
            date(2026, 11, 27),
        )
        self.assertAlmostEqual(cm.bars[0].close, 104.50)
        with self.assertRaises(ProviderSchemaError):
            parse_india_udiff_csv(
                cm_csv,
                (FetchTarget("XNSE:ACME", "ACME", config={"isin": "INE999999999"}),),
                date(2026, 11, 27),
            )

        # P1-4: B3 FATCOT=1000 divides OHLC by 100 * 1000
        rec_1000 = (
            "012026112702ACME3       010ACME SA     ON           R$  "
            + f"{11355000:013d}{11500000:013d}{11100000:013d}{11300000:013d}{11425000:013d}"
            + "0" * 31
            + f"{25000:018d}"
            + "0" * 40
            + f"{1000:07d}"  # 210:217 FATCOT=1000
            + "0" * 13
            + "BRACMEACNOR0000"
        )
        b3 = parse_b3_cotahist(
            rec_1000,
            (FetchTarget("BVMF:ACME3", "ACME3", config={"isin": "BRACMEACNOR0"}),),
            date(2026, 11, 27),
        )
        self.assertAlmostEqual(b3.bars[0].close, 114.25)

        # P1-5: BoC rejects non-CAD FX pairs and preserves 0.0 yields
        with self.assertRaises(ValidationError):
            BankOfCanadaSource(mode="fx").fetch(
                FetchTask("boc", (FetchTarget("FX:USD/EUR", "USD/EUR"),), date(2026, 11, 27), date(2026, 11, 27))
            )
        zero_y = parse_boc_yields({"observations": [{"d": "2026-11-30", "BD.CDN.2YR.DQ.YLD": {"v": 0.0}}]})
        self.assertEqual(zero_y.points[0].value, 0.0)

        # P1-6: CentralBankSeriesSource fails closed on empty observations
        cb_empty = CentralBankSeriesSource(
            service=SimpleNamespace(get_series=lambda *a, **k: SimpleNamespace(observations=[]))
        )
        with self.assertRaises(ProviderSchemaError):
            cb_empty.fetch(
                FetchTask(
                    "centralbank", (FetchTarget("ECB:10Y", "ecb:YC:TEST"),), date(2026, 11, 1), date(2026, 11, 30)
                )
            )

        # P1-7: Euronext rejects typo in price_unit
        with self.assertRaises(ValidationError):
            parse_euronext_csv(
                "x",
                "XPAR:BAD",
                isin="FR0000000099",
                mic="XPAR",
                start=date(2026, 12, 1),
                end=date(2026, 12, 1),
                price_unit="pct-of-par",
            )

        # P1-8: TAIFEX routes MTX dynamically (not hardcoded TX) and ignores after-hours
        seen_urls: list[str] = []

        def fake_get(url, **_kw):
            seen_urls.append(url)
            return (
                "交易日期,契約,到期月份(週別),開盤價,最高價,最低價,收盤價,成交量,結算價,交易時段\n"
                "2026/11/27,MTX,202612,39000,39100,38900,39050,100,39050,盤後\n"
                "2026/11/27,MTX,202612,39525,39652,39050,39363,59337,39350,一般\n"
            ).encode("cp950")

        mtx_batch = TaifexSource(get_bytes=fake_get).fetch(
            FetchTask(
                "taifex",
                (FetchTarget("XTAF:MTX-202612", "MTX", config={"expiry": "202612"}),),
                date(2026, 11, 27),
                date(2026, 11, 27),
            )
        )
        self.assertIn("commodity_id=MTX", seen_urls[0])
        self.assertAlmostEqual(mtx_batch.bars[0].close, 39350.0)

        # Calendar coverage: default_calendar() must handle all 6 new MICs without InvalidCalendarName
        from eod_market_data.calendars import default_calendar

        cal = default_calendar()
        for mic in ("XNSE", "XBOM", "XTAI", "XTAF", "XHKF", "BVMF"):
            self.assertTrue(cal.is_session(mic, date(2026, 11, 27)), msg=mic)
            self.assertIsNotNone(cal.session_close_utc(mic, date(2026, 11, 27)))
            self.assertEqual(cal.expected_session(mic, date(2026, 11, 28)), date(2026, 11, 27))

    def test_v031_live_e2e_regressions(self):
        # 1. HKEX futures two-column header (Prev. Trading Day vs Trading Day of the Exchange)
        two_col_html = (
            "<TITLE>HANG SENG INDEX FUTURES DAILY MARKET REPORT</TITLE>\n"
            "          Prev. Trading Day of the Exchange                       Trading Day of the Exchange\n"
            "          30 NOV 2026, MONDAY                                     01 DEC 2026, TUESDAY\n"
            "  DEC-26   22,860  22,906  22,629  22,669  14,348  |  22,615  22,834  22,561  53,788   22,820      -54  |\n"
        )
        hkf = parse_hkex_futures_report(
            two_col_html,
            (FetchTarget("XHKF:HSIF-DEC26", "DEC-26"),),
            date(2026, 12, 1),
        )
        self.assertAlmostEqual(hkf.bars[0].close, 22820.0)
        self.assertEqual(hkf.bars[0].volume, 53788.0)

        # 2. LSE apidata parser (GBX -> GBP + OHLCV + identity validation)
        from eod_market_data.sources import parse_lse_apidata

        lse_batch = parse_lse_apidata(
            {
                "tidm": "ACME",
                "isinCode": "GB0000000001",
                "sedol": "0000001",
                "segmentCode": "SET1",
                "currency": "GBX",
                "mic": "XLON",
            },
            {
                "CURRENCY": "GBX",
                "OFF_CLS_DT": "01 December 2026",
                "OFF_CLOSE": "14,106",
                "OPEN_PRC": "14,004",
                "HIGH_1": "14,168",
                "LOW_1": "13,960",
                "ACVOL_1": "2,251,965",
            },
            "XLON:ACME",
            tidm="ACME",
            isin="GB0000000001",
            sedol="0000001",
            segment="SET1",
            quote_unit="GBX",
            session=date(2026, 12, 1),
            calendar=self.cal,
            now=self.now,
        )
        self.assertAlmostEqual(lse_batch.bars[0].close, 141.06)
        self.assertAlmostEqual(lse_batch.bars[0].volume or 0.0, 2251965.0)

        # 3. US Treasury "1.5 Month" alias
        from eod_market_data.sources import parse_treasury_csv

        tr = parse_treasury_csv('Date,"1 Mo","1.5 Month","10 Yr"\n12/01/2026,4.30,4.32,5.06\n')
        by_sid = {p.series_id: p.value for p in tr.points}
        self.assertAlmostEqual(by_sid["UST_PAR:1.5M"], 0.0432)
        self.assertAlmostEqual(by_sid["UST_PAR:10Y"], 0.0506)

        # 4. Top-level QueryService export + point-only instruments do not trigger empty_instrument warning
        import tempfile
        from pathlib import Path

        from eod_market_data import Batch, Instrument, MarketDB, Point, QueryService, ReadStore
        from eod_market_data.quality import check_db

        with tempfile.TemporaryDirectory() as tmp:
            db = MarketDB(Path(tmp) / "m.db")
            db.ingest(
                Batch(
                    source="test",
                    instruments=(Instrument("NYFED:SOFR", kind="rate", currency="USD"),),
                    points=(Point("NYFED:SOFR", date(2026, 12, 1), "nyfed", "yield_pct", 0.0403),),
                )
            )
            ro = ReadStore.open(db.path)
            self.assertIsNotNone(QueryService(ro))
            rep = check_db(ro, as_of=date(2026, 12, 1))
            self.assertEqual(rep["warnings"], 0)

    def test_v040_gzip_point_planner_and_parallel_sync(self):
        import gzip
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from eod_market_data import Batch, Instrument, MarketDB, Point, ReadStore
        from eod_market_data.sources import (
            BankOfCanadaSource,
            CentralBankSeriesSource,
            EuronextSource,
            NyFedRatesSource,
            TreasurySource,
            http_get_bytes,
            plan_tasks,
        )

        # 1. http_get_bytes transparently decompresses gzip responses
        payload = b"hello market data" * 20
        gz_bytes = gzip.compress(payload)

        class _FakeResp:
            def __init__(self) -> None:
                self.headers = {"Content-Encoding": "gzip"}

            def read(self):
                return gz_bytes

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        with patch("eod_market_data.sources.base._NO_REDIRECT_OPENER.open", return_value=_FakeResp()):
            self.assertEqual(http_get_bytes("https://cdn.cboe.com/data.csv"), payload)

        # 2. Point-aware plan_tasks emits 0 tasks when point series are already stored
        with tempfile.TemporaryDirectory() as tmp:
            db = MarketDB(Path(tmp) / "m.db")
            d1 = date(2026, 12, 1)
            db.ingest(
                Batch(
                    source="seed",
                    instruments=(
                        Instrument("NYFED:SOFR", kind="rate", currency="USD"),
                        Instrument("UST_PAR:10Y", kind="rate", currency="USD"),
                        Instrument("BOC_PAR:10Y", kind="rate", currency="CAD"),
                        Instrument("FX:USD/CAD", kind="fx", currency="CAD"),
                        Instrument("ECB_AAA:10Y", kind="rate", currency="EUR"),
                        Instrument(
                            "XPAR:FR0000000099", kind="bond", price_unit="pct_of_par", currency="EUR", mic="XPAR"
                        ),
                    ),
                    points=(
                        Point("NYFED:SOFR", d1, "nyfed", "yield_pct", 0.0403),
                        Point("UST_PAR:10Y", d1, "treasury", "yield_pct", 0.0506),
                        Point("BOC_PAR:10Y", d1, "boc", "yield_pct", 0.037),
                        Point("USD/CAD", d1, "boc", "fx_rate", 1.4265),
                        Point("ECB_AAA:10Y", d1, "ecb", "yield_pct", 0.0331),
                        Point("XPAR:FR0000000099", d1, "euronext", "clean_price_pct", 95.27),
                    ),
                )
            )
            ro = ReadStore.open(db.path)
            for src, tgt in [
                (NyFedRatesSource(), FetchTarget("NYFED:SOFR", "SOFR")),
                (TreasurySource(), FetchTarget("UST_PAR:10Y", "UST_PAR")),
                (BankOfCanadaSource(mode="yields"), FetchTarget("BOC_PAR:10Y", "10Y")),
                (BankOfCanadaSource(mode="fx"), FetchTarget("FX:USD/CAD", "USD/CAD")),
                (CentralBankSeriesSource(), FetchTarget("ECB_AAA:10Y", "ecb:YC:B.U2.EUR.4F.G_N_A.SV_C_YM.SR_10Y")),
                (EuronextSource(), FetchTarget("XPAR:FR0000000099", "FR0000000099-XPAR", mic="XPAR")),
            ]:
                tasks = plan_tasks(src, (tgt,), start=d1, end=d1, store=ro, calendar=self.cal, now=self.now)
                self.assertEqual(tasks, [], msg=f"Expected 0 repeat tasks for {src.name}")
