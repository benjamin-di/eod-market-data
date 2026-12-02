"""Tests for Slice 3: unified PullSource parsers (Euronext, HKEX bulk, LSE, Nasdaq/NYSE, Treasury, ECB, TwelveData) and SyncPlanner."""

from __future__ import annotations

import unittest
from datetime import UTC, date, datetime
from types import SimpleNamespace

from eod_market_data.calendars import WeekdaySessionCalendar
from eod_market_data.models import ProviderRateLimitError, ProviderSchemaError
from eod_market_data.sources import (
    CentralBankFxSource,
    EuronextSource,
    FetchTarget,
    FetchTask,
    HkexSource,
    LseSource,
    NasdaqSource,
    TreasurySource,
    TwelveDataFxSource,
    parse_euronext_csv,
    parse_hkex_dayquot,
    parse_lse_close,
    parse_nasdaq_historical,
    parse_treasury_csv,
    parse_twelvedata_fx,
    plan_tasks,
)


class SourcesAndPlannerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cal = WeekdaySessionCalendar()
        self.now = datetime(2026, 9, 19, 0, 0, tzinfo=UTC)

    def test_euronext_csv_bom_and_fail_closed_checks(self):
        csv_text = (
            '\ufeff"Historical Data"\n'
            '"From 2026-09-14 to 2026-09-18"\n'
            "FR0000000001\n"
            'Date;Open;High;Low;Last;Close;"Number of Shares";"Number of Trades";Turnover;vwap\n'
            "18/09/2026;79.49;80.93;79.40;80.47;80.47;2808975;14727;225613877;80.3189\n"
            "17/09/2026;78.00;79.50;77.80;79.20;79.20;1900000;11000;150000000;79.10\n"
        )
        batch = parse_euronext_csv(
            csv_text,
            "XPAR:DEMO:EUR",
            isin="FR0000000001",
            mic="XPAR",
            start=date(2026, 9, 17),
            end=date(2026, 9, 18),
            calendar=self.cal,
            now=self.now,
        )
        self.assertEqual(len(batch.bars), 2)
        self.assertEqual(batch.bars[1].close, 80.47)
        self.assertEqual(batch.bars[1].volume, 2808975.0)
        self.assertEqual(batch.bars[1].basis, "unadjusted")

        # ISIN mismatch fails closed
        with self.assertRaisesRegex(ProviderSchemaError, "ISIN mismatch"):
            parse_euronext_csv(
                csv_text,
                "XPAR:DEMO:EUR",
                isin="NL0000000002",
                mic="XPAR",
                start=date(2026, 9, 17),
                end=date(2026, 9, 18),
                calendar=self.cal,
                now=self.now,
            )

        # Empty rows (like XATH) fails closed
        empty_xath = (
            '"Historical Data"\n'
            '"From 2026-09-14 to 2026-09-18"\n'
            "GR0000000001\n"
            'Date;Open;High;Low;Last;Close;"Number of Shares";"Number of Trades";Turnover\n'
        )
        with self.assertRaisesRegex(ProviderSchemaError, "no completed sessions"):
            parse_euronext_csv(
                empty_xath,
                "XATH:DEMO:EUR",
                isin="GR0000000001",
                mic="XATH",
                start=date(2026, 9, 17),
                end=date(2026, 9, 18),
                calendar=self.cal,
                now=self.now,
            )

    def test_hkex_bulk_venue_date_planner_and_parser(self):
        targets = (
            FetchTarget("XHKG:0001", "00001", mic="XHKG", currency="HKD", config={"hkex_name": "DEMO ONE"}),
            FetchTarget("XHKG:9999", "09999", mic="XHKG", currency="HKD", config={"hkex_name": "DEMO TWO"}),
        )
        src = HkexSource(calendar=self.cal)
        tasks = plan_tasks(
            src,
            targets,
            start=date(2026, 9, 18),
            end=date(2026, 9, 18),
            calendar=self.cal,
            now=self.now,
        )
        # venue_date granularity groups 2 targets into 1 bulk fetch task!
        self.assertEqual(len(tasks), 1)
        self.assertEqual(len(tasks[0].targets), 2)

        html = (
            "THE STOCK EXCHANGE OF HONG KONG LIMITED\n"
            "DATE: 18 SEP 2026 (FRIDAY)\n"
            '<a name="quotations">QUOTATIONS</a>\n'
            "CODE  NAME     CUR  PRV.CLO./  ASK/  HIGH/  SHARES TRADED/\n"
            "                    CLOSING    BID   LOW    TURNOVER ($)\n"
            "    1 DEMO ONE HKD    50.00    51.00   52.00  100,000\n"
            "                      51.50    51.00   49.50  5,100,000\n"
            " 9999 DEMO TWO HKD   100.00   102.00  105.00  500,000\n"
            "                     103.50   103.00   99.50  51,000,000\n"
            '<a name="sales_all">SALES</a>'
        )
        batch = parse_hkex_dayquot(html, targets, date(2026, 9, 18), calendar=self.cal, now=self.now)
        self.assertEqual(len(batch.bars), 2)
        by_id = {b.instrument_id: b for b in batch.bars}
        self.assertAlmostEqual(by_id["XHKG:0001"].close, 51.5)
        self.assertIsNone(by_id["XHKG:0001"].open)
        self.assertAlmostEqual(by_id["XHKG:9999"].close, 103.5)

    def test_lse_gbx_normalization_and_volume_none(self):
        payload = {
            "tidm": "DEMO",
            "isin": "GB0000000002",
            "sedol": "0000001",
            "currency": "GBX",
            "segment": "SET1",
            "islse": True,
            "ismidprice": False,
            "csm": "DEMO.LSEUK",
            "lastclosedate": "2026-09-18T15:35:00",
            "lastclose": 245.5,
        }
        batch = parse_lse_close(
            payload,
            "XLON:DEMO:GBP",
            tidm="DEMO",
            isin="GB0000000002",
            sedol="0000001",
            segment="SET1",
            quote_unit="GBX",
            session=date(2026, 9, 18),
            calendar=self.cal,
            now=self.now,
        )
        self.assertEqual(len(batch.bars), 1)
        self.assertAlmostEqual(batch.bars[0].close, 2.455)
        self.assertIsNone(batch.bars[0].volume)
        self.assertEqual(batch.bars[0].basis, "unadjusted")

    def test_nasdaq_supports_nyse_listing(self):
        payload = {
            "status": {"rCode": 200},
            "data": {
                "symbol": "ACME",
                "tradesTable": {
                    "headers": {"date": "Date", "close": "Close/Last", "volume": "Volume"},
                    "rows": [
                        {
                            "date": "09/18/2026",
                            "open": "$149.00",
                            "high": "$151.00",
                            "low": "$148.50",
                            "close": "$150.25",
                            "volume": "1,200,000",
                        }
                    ],
                },
            },
        }
        batch = parse_nasdaq_historical(
            payload,
            "XNYS:ACME",
            symbol="ACME",
            mic="XNYS",
            start=date(2026, 9, 18),
            end=date(2026, 9, 18),
            calendar=self.cal,
            now=self.now,
        )
        self.assertEqual(batch.bars[0].close, 150.25)
        self.assertEqual(batch.bars[0].basis, "split_adjusted")
        self.assertEqual(batch.bars[0].volume, 1200000.0)

    def test_treasury_all_tenors_including_1_5m_and_2m(self):
        csv_text = (
            "Date,1 Mo,1.5 Mo,2 Mo,3 Mo,4 Mo,6 Mo,1 Yr,10 Yr,30 Yr\n"
            "09/18/2026,4.30,4.28,4.26,4.25,4.22,4.20,4.10,4.15,4.45\n"
        )
        batch = parse_treasury_csv(csv_text)
        by_sid = {p.series_id: p.value for p in batch.points}
        self.assertAlmostEqual(by_sid["UST_PAR:1.5M"], 0.0428)
        self.assertAlmostEqual(by_sid["UST_PAR:2M"], 0.0426)
        self.assertAlmostEqual(by_sid["UST_PAR:4M"], 0.0422)
        self.assertAlmostEqual(by_sid["UST_PAR:10Y"], 0.0415)

    def test_centralbank_ecb_fx_source_offline_contract(self):
        class _FakeCB:
            def __init__(self) -> None:
                self.calls: list[str] = []

            def get_series(self, key: str, *, start: str, end: str):
                self.calls.append(key)
                return SimpleNamespace(
                    observations=[
                        {"date": "2026-09-17", "value": 1.1125},
                        {"date": "2026-09-18", "value": 1.1180},
                    ]
                )

        fake_cb = _FakeCB()
        src = CentralBankFxSource(service=fake_cb)
        task = FetchTask(
            source_name="ecb",
            targets=(FetchTarget("FX:EUR/USD", "EUR/USD"),),
            start_date=date(2026, 9, 17),
            end_date=date(2026, 9, 18),
        )
        batch = src.fetch(task)
        self.assertEqual(fake_cb.calls, ["ecb:EXR:D.USD.EUR.SP00.A"])
        self.assertEqual(len(batch.points), 2)
        self.assertEqual(batch.points[0].series_id, "EUR/USD")
        self.assertEqual(batch.points[0].field, "fx_rate")
        self.assertAlmostEqual(batch.points[1].value, 1.1180)

    def test_yfinance_source_full_history_split_refresh_and_gbx_dividend_guard(self):
        import pandas as pd

        from eod_market_data.sources.yfinance import YFinanceSource

        calls: list[tuple[str, date, date]] = []

        def fake_download(sym: str, s: date, e: date):
            calls.append((sym, s, e))
            if s == date(2026, 9, 1):
                return pd.DataFrame(
                    {
                        "Open": [100.0, 100.0],
                        "High": [102.0, 103.0],
                        "Low": [99.0, 99.0],
                        "Close": [101.0, 102.0],
                        "Volume": [1000.0, 2000.0],
                        "Stock Splits": [0.0, 2.0],
                        "Dividends": [0.0, 0.5],
                    },
                    index=pd.to_datetime(["2026-09-01", "2026-09-18"]),
                )
            return pd.DataFrame(
                {
                    "Open": [100.0],
                    "High": [103.0],
                    "Low": [99.0],
                    "Close": [102.0],
                    "Volume": [2000.0],
                    "Stock Splits": [2.0],
                    "Dividends": [0.5],
                },
                index=pd.to_datetime(["2026-09-18"]),
            )

        src = YFinanceSource(calendar=self.cal, download_fn=fake_download, now_fn=lambda: self.now)
        tgt = FetchTarget(
            "XLON:DEMO:GBP",
            "DEMO.L",
            mic="XLON",
            currency="GBP",
            config={"quote_divisor": 100.0, "history_start": "2026-09-01"},
        )
        batch = src.fetch(FetchTask("yfinance", (tgt,), date(2026, 9, 18), date(2026, 9, 18)))
        # Split detected on narrow fetch -> automatically re-fetched from history_start!
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][1], date(2026, 9, 1))
        self.assertEqual(len(batch.replace_windows), 1)
        self.assertEqual(batch.replace_windows[0].start_date, date(2026, 9, 1))
        # Close divided by 100 (GBX -> GBP), but GBX dividend skipped without explicit dividend_divisor
        self.assertAlmostEqual(batch.bars[0].close, 1.01)
        self.assertEqual([a.kind for a in batch.actions], ["split"])

    def test_twelvedata_rate_limit_and_sources_protocol(self):
        with self.assertRaises(ProviderRateLimitError):
            parse_twelvedata_fx(
                {"status": "error", "code": 429, "message": "limit"},
                series_id="EUR/USD",
                start=date(2026, 9, 18),
                end=date(2026, 9, 18),
            )
        # Ensure all source classes expose name/basis/granularity
        for cls in (
            LseSource,
            EuronextSource,
            HkexSource,
            NasdaqSource,
            TreasurySource,
            TwelveDataFxSource,
            CentralBankFxSource,
        ):
            inst = cls()
            self.assertTrue(inst.name)
            self.assertIn(inst.basis, {"unadjusted", "split_adjusted"})
            self.assertIn(inst.granularity, {"symbol_range", "venue_date", "symbol_batch"})
