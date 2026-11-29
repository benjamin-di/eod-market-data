"""Synthetic tests for all providers, security/redaction guards, FX backfill, and CLI."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd

from eod_market_data import cli, fx_backfill, store
from eod_market_data.providers import alphavantage, exchange_closes, lse, treasury, twelvedata
from eod_market_data.providers import yfinance as yf_provider


class _FakeResponse:
    def __init__(self, body: bytes):
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class YFinanceTests(unittest.TestCase):
    def test_fetch_prices_multiindex_and_split_preservation(self):
        idx = pd.to_datetime(["2026-09-07", "2026-09-08"])
        cols = pd.MultiIndex.from_tuples([("Close", "ACME"), ("Volume", "ACME"), ("Stock Splits", "ACME")])
        raw = pd.DataFrame([[100.0, 500.0, 0.0], [float("nan"), 0.0, 2.0]], index=idx, columns=cols)
        with patch("eod_market_data.providers.yfinance._yf_download_once", return_value=raw):
            df = yf_provider.fetch_prices("ACME", date(2026, 9, 7), date(2026, 9, 8))
        self.assertEqual(list(df.index), [date(2026, 9, 7), date(2026, 9, 8)])
        self.assertEqual(df.loc[date(2026, 9, 7), "Close"], 100.0)
        self.assertEqual(df.loc[date(2026, 9, 8), "Stock Splits"], 2.0)

    def test_fx_base_per_local_and_fetch_dividends(self):
        fx_series = pd.Series({date(2026, 9, 7): 1.25})
        self.assertAlmostEqual(yf_provider.fx_base_per_local(fx_series, date(2026, 9, 8)), 0.8)
        self.assertIsNone(yf_provider.fx_base_per_local(fx_series, date(2026, 9, 1)))

        fake_ticker = MagicMock()
        fake_ticker.dividends = pd.Series([0.5, 0.75], index=pd.to_datetime(["2026-09-01", "2026-09-10"]))
        with patch("eod_market_data.providers.yfinance.yf.Ticker", return_value=fake_ticker):
            divs = yf_provider.fetch_dividends("ACME", date(2026, 9, 5), date(2026, 9, 15))
        self.assertEqual(list(divs.index), [date(2026, 9, 10)])
        self.assertEqual(divs.loc[date(2026, 9, 10), "Amount"], 0.75)

    def test_fetch_splits_fails_closed_on_none_or_error(self):
        self.assertEqual(yf_provider.fetch_splits(""), set())
        fake_none = MagicMock(splits=None)
        with patch("eod_market_data.providers.yfinance.yf.Ticker", return_value=fake_none):
            self.assertIsNone(yf_provider.fetch_splits("ACME"))
        with patch("eod_market_data.providers.yfinance.yf.Ticker", side_effect=RuntimeError("boom")):
            self.assertIsNone(yf_provider.fetch_splits("ACME"))
        fake_ok = MagicMock(splits=pd.Series([2.0, 0.0], index=pd.to_datetime(["2026-09-08", "2026-09-09"])))
        with patch("eod_market_data.providers.yfinance.yf.Ticker", return_value=fake_ok):
            self.assertEqual(yf_provider.fetch_splits("ACME"), {date(2026, 9, 8)})


class LseTests(unittest.TestCase):
    def setUp(self):
        self.listing = lse.Listing(
            isin="GB0000000002",
            bloomberg="DEMO LN",
            currency="GBP",
            tidm="DEMO",
            sedol="0000001",
            segment="SET1",
            quote_unit="GBX",
            yahoo_close_compatible=True,
        )

    def test_listing_rejects_unsafe_tidm(self):
        with self.assertRaisesRegex(ValueError, "Invalid LSE TIDM"):
            lse.Listing("GB0000000002", "DEMO LN", "GBP", "../evil", "0000001", "SET1", "GBX")

    def test_parse_close_valid_and_fail_closed_rejections(self):
        payload = {
            "tidm": "DEMO",
            "isin": "GB0000000002",
            "sedol": "0000001",
            "currency": "GBX",
            "segment": "SET1",
            "islse": True,
            "ismidprice": False,
            "csm": "DEMO.LSEUK",
            "lastclosedate": "2026-09-10T15:35:00",
            "lastclose": 245.5,
        }
        now = datetime(2026, 9, 10, 17, 0, tzinfo=UTC)
        obs = lse.parse_close(payload, self.listing, date(2026, 9, 10), now=now)
        self.assertEqual(obs["Close"], 245.5)
        self.assertEqual(obs["Source"], "LSE (DEMO)")

        for bad in (
            dict(payload, isin="GB9999999999"),
            dict(payload, ismidprice=True),
            dict(payload, lastclosedate="2026-09-10T14:00:00"),
            dict(payload, lastclose=True),
            dict(payload, lastclose=-5),
        ):
            with self.assertRaises(ValueError):
                lse.parse_close(bad, self.listing, date(2026, 9, 10), now=now)

    def test_mappings_classify_history_and_quote_basis(self):
        example = Path(__file__).resolve().parents[1] / "examples" / "universe.yaml"
        found = lse.mappings(example)
        self.assertIn(("GB0000000002", "DEMO LN", "GBP"), found)

        frame = pd.DataFrame(
            [
                {
                    "ISIN": "GB0000000002",
                    "Bloomberg": "DEMO LN",
                    "Currency": "GBP",
                    "Ticker": "DEMO.L",
                    "Source": "yfinance (DEMO.L); split event 2",
                    "Price basis": "",
                }
            ]
        )
        labeled = lse.classify_history(frame, [self.listing])
        self.assertEqual(labeled.loc[0, "Price basis"], lse.PRICE_BASIS)

        hk_row = {
            "Ticker": "9999.HK",
            "ISIN": "HK0000000003",
            "Bloomberg": "9999 HK",
            "Currency": "HKD",
            "Asset class": "Equity",
            "Source": "HKEX (09999) [gap-fill]",
            "Price basis": "",
        }
        self.assertEqual(
            lse.quote_basis(hk_row, hkex_listings={("9999.HK", "HK0000000003", "9999 HK"): "HKEX (09999) [gap-fill]"}),
            "XHKG native session close v1:9999 HK:HKD",
        )


class ExchangeCloseTests(unittest.TestCase):
    def test_listing_rejects_unsafe_symbol(self):
        with self.assertRaisesRegex(ValueError, "Invalid exchange symbol"):
            exchange_closes.Listing("US0000000001", "ACME US", "ACME", "USD", "Nasdaq", "ACME/../x", "XNYS", "Acme")

    def test_nasdaq_and_hkex_parsers_and_rejections(self):
        nasdaq_listing = exchange_closes.Listing(
            "US0000000001", "ACME US", "ACME", "USD", "Nasdaq", "ACME", "XNYS", "Acme"
        )
        payload = {
            "status": {"rCode": 200},
            "data": {
                "symbol": "ACME",
                "tradesTable": {
                    "headers": {"date": "Date", "close": "Close/Last", "volume": "Volume"},
                    "rows": [{"date": "09/18/2026", "close": "$150.25", "volume": "1,200,000"}],
                },
            },
        }
        now = datetime(2026, 9, 19, 0, 0, tzinfo=UTC)
        obs = exchange_closes.parse_nasdaq(payload, nasdaq_listing, date(2026, 9, 18), now=now)
        self.assertEqual(obs["Close"], 150.25)

        # Before session close + 15m fails closed
        too_early = datetime(2026, 9, 18, 20, 5, tzinfo=UTC)
        with self.assertRaisesRegex(ValueError, "completed exchange session"):
            exchange_closes.parse_nasdaq(payload, nasdaq_listing, date(2026, 9, 18), now=too_early)

        hk_listing = exchange_closes.Listing(
            "HK0000000003", "9999 HK", "9999.HK", "HKD", "HKEX", "09999", "XHKG", "DEMO HK"
        )
        html = (
            "THE STOCK EXCHANGE OF HONG KONG LIMITED\n"
            "DATE: 18 SEP 2026 (FRIDAY)\n"
            '<a name="quotations">QUOTATIONS</a>\n'
            "CODE  NAME     CUR  PRV.CLO./  ASK/  HIGH/  SHARES TRADED/\n"
            "                    CLOSING    BID   LOW    TURNOVER ($)\n"
            " 9999 DEMO HK  HKD   100.00   102.00  105.00  500,000\n"
            "                     103.50   103.00   99.50  51,000,000\n"
            '<a name="sales_all">SALES</a>'
        )
        hk_obs = exchange_closes.parse_hkex(html, hk_listing, date(2026, 9, 18), now=now)
        self.assertEqual(hk_obs["Close"], 103.5)

        # Close outside [low, high] fails closed
        bad_range = html.replace("103.50", "110.00")
        with self.assertRaisesRegex(ValueError, "trading range"):
            exchange_closes.parse_hkex(bad_range, hk_listing, date(2026, 9, 18), now=now)


class ProviderSecurityAndQuotaTests(unittest.TestCase):
    def setUp(self):
        alphavantage.reset_state()

    def test_twelvedata_redacts_api_key_in_error_logs_and_gold_rejections(self):
        sentinel = "synthetic-td-value"
        err_payload = json.dumps({"status": "error", "message": f"Invalid apikey={sentinel}"}).encode()
        stderr = io.StringIO()
        with (
            patch.dict(os.environ, {"TWELVEDATA_API_KEY": sentinel}, clear=False),
            patch("eod_market_data.providers.twelvedata._td_throttle"),
            patch("eod_market_data.providers.twelvedata.urlopen", return_value=_FakeResponse(err_payload)),
            patch("sys.stderr", stderr),
        ):
            df = twelvedata.fetch_twelvedata("ACME", date(2026, 9, 18), date(2026, 9, 18))
        self.assertTrue(df.empty)
        self.assertNotIn(sentinel, stderr.getvalue())
        self.assertIn("[REDACTED]", stderr.getvalue())

        # Gold spot rejections: naive now and bad meta
        with self.assertRaisesRegex(ValueError, "aware time"):
            twelvedata.daily_gold_closes(
                {
                    "meta": {
                        "symbol": "XAU/USD",
                        "interval": "1h",
                        "currency_base": "Gold Spot",
                        "currency_quote": "US Dollar",
                        "type": "Precious Metal",
                    },
                    "values": [],
                },
                date(2026, 9, 18),
                date(2026, 9, 18),
                datetime(2026, 9, 19, 12, 0),
            )

    def test_alphavantage_enforces_quota_and_redacts_key(self):
        sentinel = "synthetic-av-value"
        quota_payload = json.dumps({"Note": f"Quota exceeded for key {sentinel}"}).encode()
        stderr = io.StringIO()
        with (
            patch.dict(os.environ, {"ALPHAVANTAGE_API_KEY": sentinel}, clear=False),
            patch(
                "eod_market_data.providers.alphavantage.urlopen", return_value=_FakeResponse(quota_payload)
            ) as mock_open,
            patch("sys.stderr", stderr),
        ):
            df1 = alphavantage.fetch_alphavantage("ACME", date(2026, 9, 18), date(2026, 9, 18))
            # Second call must short-circuit immediately because _av_quota is set.
            df2 = alphavantage.fetch_alphavantage("ACME", date(2026, 9, 18), date(2026, 9, 18))
        self.assertTrue(df1.empty)
        self.assertTrue(df2.empty)
        self.assertEqual(mock_open.call_count, 1)
        self.assertNotIn(sentinel, stderr.getvalue())

    def test_treasury_january_rollover_and_https_guard(self):
        with self.assertRaisesRegex(ValueError, "https://"):
            treasury._http_get("http://home.treasury.gov/test")
        csv_prev = (
            b"Date,1 Mo,3 Mo,6 Mo,1 Yr,2 Yr,3 Yr,5 Yr,7 Yr,10 Yr,20 Yr,30 Yr\n"
            b"12/31/2025,4.30,4.25,4.20,4.10,4.00,3.95,3.90,4.05,4.15,4.40,4.45\n"
        )
        csv_cur = b"Date,1 Mo,3 Mo,6 Mo,1 Yr,2 Yr,3 Yr,5 Yr,7 Yr,10 Yr,20 Yr,30 Yr\n"
        with patch("eod_market_data.providers.treasury._http_get", side_effect=[csv_prev, csv_cur]):
            curve, d = treasury.treasury_by_label(date(2026, 1, 2))
        self.assertEqual(d, date(2025, 12, 31))
        self.assertAlmostEqual(curve["10Y"], 0.0415)


class BackfillAndCLITests(unittest.TestCase):
    def test_append_missing_rejects_bad_values_and_prepare_guards(self):
        with self.assertRaisesRegex(ValueError, "Invalid FX"):
            fx_backfill.append_missing(
                [],
                [
                    {
                        "Date": "2026-09-18",
                        "ISIN": "FX:EURJPY=X",
                        "Bloomberg": "EURJPY=X",
                        "Currency": "JPY",
                        "Asset class": "FX",
                        "Close local": "nan",
                    }
                ],
            )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "market-data-history.csv"
            out = root / "candidate.csv"
            store.upsert_series(
                [
                    {
                        "Date": date(2026, 9, 17),
                        "ISIN": "FX:USDJPY=X",
                        "Ticker": "USDJPY=X",
                        "Bloomberg": "USDJPY=X",
                        "Name": "FX USDJPY=X",
                        "Asset class": "FX",
                        "Currency": "JPY",
                        "Close local": 141.0,
                        "FX EUR/Local": None,
                        "Close EUR": None,
                        "Volume": 0.0,
                        "Source": "Twelve Data (USD/JPY)",
                        "Price basis": "",
                    }
                ],
                src,
            )
            with self.assertRaisesRegex(ValueError, "base_currency"):
                fx_backfill.prepare(src, ["JPY"], date(2026, 9, 17), date(2026, 9, 18), out, base_currency="US")
            with self.assertRaisesRegex(ValueError, "collides"):
                fx_backfill.prepare(src, ["JPY"], date(2026, 9, 17), date(2026, 9, 18), root / "bad.audit.json")

            fake_series = pd.Series({date(2026, 9, 17): 999.0, date(2026, 9, 18): 142.5})
            with patch("eod_market_data.providers.twelvedata.fetch_twelvedata_fx", return_value=fake_series):
                audit = fx_backfill.prepare(
                    src, ["JPY"], date(2026, 9, 17), date(2026, 9, 18), out, base_currency="USD"
                )
            self.assertEqual(audit["added_rows"], 1)
            self.assertEqual(audit["existing_rows_changed"], 0)
            self.assertTrue(out.with_suffix(".audit.json").exists())

            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = cli.main(["inspect", "--store", str(out)])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(buf.getvalue())["rows"], 2)

            # CLI error path returns non-zero cleanly
            err = io.StringIO()
            with patch("sys.stderr", err):
                rc_err = cli.main(
                    [
                        "backfill-fx",
                        "--source",
                        str(src),
                        "--out",
                        str(out),
                        "--currency",
                        "JPY",
                        "--start",
                        "2026-09-18",
                        "--end",
                        "2026-09-17",
                    ]
                )
            self.assertEqual(rc_err, 1)
