"""Tests for Slice 1: zero-dep models, SQLite MarketDB, ReadStore, snapshots, and exact split/TR math."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

from eod_market_data.db import MarketDB
from eod_market_data.models import (
    Bar,
    BasisMismatchError,
    Batch,
    CorporateAction,
    Identifier,
    Instrument,
    Point,
    ReplaceWindow,
    ValidationError,
)
from eod_market_data.read import ReadStore


class FoundationDBTests(unittest.TestCase):
    def test_zero_third_party_imports_in_core_read_and_db(self):
        """Mutant proof: core models/schema/actions/db/read must import with zero 3rd-party packages."""
        src_dir = Path(__file__).resolve().parents[1] / "src"
        code = (
            "import sys\n"
            "class _Blocker:\n"
            "    def find_spec(self, name, path, target=None):\n"
            "        if name.split('.')[0] in {'pandas', 'numpy', 'yfinance', 'requests', 'yaml', 'exchange_calendars'}:\n"
            "            raise ImportError(f'blocked {name}')\n"
            "sys.meta_path.insert(0, _Blocker())\n"
            f"sys.path.insert(0, {str(src_dir)!r})\n"
            "import eod_market_data\n"
            "import eod_market_data.models\n"
            "import eod_market_data.schema\n"
            "import eod_market_data.actions\n"
            "import eod_market_data.db\n"
            "import eod_market_data.read\n"
            "import eod_market_data.service\n"
            "import eod_market_data.exporters\n"
            "import eod_market_data.quality\n"
            "import eod_market_data.legacy_csv\n"
            "import eod_market_data.mcp_server\n"
            "import eod_market_data.calendars\n"
            "import eod_market_data.config\n"
            "import eod_market_data.cli\n"
            "import eod_market_data.sources\n"
            "print('STDLIB_OK')\n"
        )
        proc = subprocess.run([sys.executable, "-S", "-c", code], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("STDLIB_OK", proc.stdout)

    def test_provider_coexistence_no_frankenstein_bars_and_policy_resolution(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "market.sqlite3"
            db = MarketDB(db_path)
            db.set_source_policy("bars", ["manual", "lse", "yfinance"])

            inst = Instrument("XLON:DEMO:GBP", "equity", "currency", "GBP", "XLON", "Demo PLC")
            ident = Identifier("XLON:DEMO:GBP", "lse_tidm", "DEMO", config={"sedol": "0000001"})
            d1, d2 = date(2026, 9, 7), date(2026, 9, 8)

            # Ingest yfinance OHLCV (split_adjusted) and LSE close-only (unadjusted, volume=None)
            res = db.ingest(
                Batch(
                    source="test-sync",
                    instruments=(inst,),
                    identifiers=(ident,),
                    bars=(
                        Bar("XLON:DEMO:GBP", d1, "yfinance", 10.0, "split_adjusted", 9.8, 10.2, 9.7, 50000.0),
                        Bar("XLON:DEMO:GBP", d2, "yfinance", 10.5, "split_adjusted", 10.1, 10.6, 10.0, 60000.0),
                        Bar("XLON:DEMO:GBP", d2, "lse", 10.55, "unadjusted"),
                    ),
                )
            )
            self.assertEqual(res.bars_upserted, 3)

            ro = ReadStore.open(db_path)
            # Both raw providers coexist without clobbering O/H/L/V
            raw_d2 = ro.raw_bars("XLON:DEMO:GBP", start=d2, end=d2)
            self.assertEqual(len(raw_d2), 2)
            by_prov = {b.provider: b for b in raw_d2}
            self.assertIsNone(by_prov["lse"].volume)
            self.assertIsNone(by_prov["lse"].open)
            self.assertEqual(by_prov["yfinance"].volume, 60000.0)

            # Mixing unadjusted (d2 from lse) + split_adjusted (d1 from yfinance) MUST fail closed!
            with self.assertRaises(BasisMismatchError):
                ro.series("XLON:DEMO:GBP", adjustment="split")

            # Selecting a single consistent provider succeeds cleanly
            lse_series = ro.series("XLON:DEMO:GBP", providers=["lse"], adjustment="as_traded")
            self.assertEqual([(b.trade_date, b.close) for b in lse_series], [(d2, 10.55)])
            yf_series = ro.series("XLON:DEMO:GBP", providers=["yfinance"], adjustment="split")
            self.assertEqual([(b.trade_date, b.close) for b in yf_series], [(d1, 10.0), (d2, 10.5)])

            # Provider cannot flip basis on subsequent ingest
            with self.assertRaises(BasisMismatchError):
                db.ingest(Batch(source="bad", bars=(Bar("XLON:DEMO:GBP", d1, "lse", 10.0, "split_adjusted"),)))

    def test_exact_rational_3_to_2_split_and_total_return_dividends(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "market.sqlite3"
            db = MarketDB(db_path)
            inst = Instrument("XPAR:ACME:EUR", "equity", "currency", "EUR", "XPAR", "Acme SA")
            d1, d2, d3 = date(2026, 6, 1), date(2026, 6, 2), date(2026, 6, 3)
            # 3:2 split on d2: pre-split close 150 -> post-split close 100 (exact 150 / (3/2) = 100.0)
            # Dividend of 2.0 on d3 with close 100 -> return (100 + 2) / 100 = +2.0%
            db.ingest(
                Batch(
                    source="euronext",
                    instruments=(inst,),
                    bars=(
                        Bar("XPAR:ACME:EUR", d1, "euronext", 150.0, "unadjusted", volume=1000.0),
                        Bar("XPAR:ACME:EUR", d2, "euronext", 100.0, "unadjusted", volume=1500.0),
                        Bar("XPAR:ACME:EUR", d3, "euronext", 100.0, "unadjusted", volume=1500.0),
                    ),
                    actions=(
                        CorporateAction("XPAR:ACME:EUR", d2, "split", "euronext", ratio_num=3, ratio_den=2),
                        CorporateAction("XPAR:ACME:EUR", d3, "dividend", "euronext", amount=2.0, currency="EUR"),
                    ),
                )
            )
            ro = ReadStore.open(db_path)
            split_s = ro.series("XPAR:ACME:EUR", providers=["euronext"], adjustment="split")
            self.assertAlmostEqual(split_s[0].close, 100.0, places=12)
            self.assertAlmostEqual(split_s[0].volume, 1500.0, places=12)
            self.assertAlmostEqual(split_s[1].close, 100.0, places=12)

            tr_s = ro.series("XPAR:ACME:EUR", providers=["euronext"], adjustment="total_return")
            # Exact daily total return from d2 -> d3: (100 + 2) / 100 = 1.02
            self.assertAlmostEqual(tr_s[2].close / tr_s[1].close, 1.02, places=12)
            # Latest bar close stays equal to current price
            self.assertAlmostEqual(tr_s[2].close, 100.0, places=12)

    def test_points_negative_yields_fx_inversion_and_snapshots(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "live.sqlite3"
            snap_path = Path(tmp) / "snap.sqlite3"
            db = MarketDB(db_path)
            d1 = date(2026, 9, 18)

            # Negative yield allowed in eod_points; non-positive close rejected in Bar
            with self.assertRaises(ValidationError):
                Bar("XNAS:BAD", d1, "yfinance", 0.0, "split_adjusted")
            with self.assertRaises(ValidationError):
                Instrument("XLON:BAD", "equity", "currency", "GBX")

            db.ingest(
                Batch(
                    source="mixed",
                    points=(
                        Point("EUR/USD", d1, "twelvedata", "fx_rate", 1.25),
                        Point("DE_BUND:2Y", d1, "ecb", "yield_pct", -0.0045),
                        Point("DE_BUND:10Y", d1, "ecb", "yield_pct", 0.0215),
                        Point("XS0000000001", d1, "manual", "clean_price_pct", 98.75),
                    ),
                )
            )
            # Live WAL read
            live_ro = ReadStore.open(db_path)
            fx_dir = live_ro.fx_rate("EUR", "USD", d1)
            fx_inv = live_ro.fx_rate("USD", "EUR", d1)
            self.assertAlmostEqual(fx_dir[0], 1.25)
            self.assertAlmostEqual(fx_inv[0], 0.8)

            curve, cdate = live_ro.yield_curve("DE_BUND", d1)
            self.assertEqual(cdate, d1)
            self.assertAlmostEqual(curve["2Y"], -0.0045)
            self.assertAlmostEqual(curve["10Y"], 0.0215)

            # Export VACUUM INTO snapshot and open with immutable=1
            db.export_snapshot(snap_path)
            snap_ro = ReadStore.open_snapshot(snap_path)
            self.assertEqual(snap_ro.summary()["points"], 4)
            bond_pts = snap_ro.points("XS0000000001", "clean_price_pct")
            self.assertEqual(len(bond_pts), 1)
            self.assertAlmostEqual(bond_pts[0].value, 98.75)

    def test_replace_window_atomically_refreshes_split_adjusted_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "market.sqlite3"
            db = MarketDB(db_path)
            inst = Instrument("XNAS:ACME", "equity", "currency", "USD", "XNAS", "Acme Corp")
            d1, d2 = date(2024, 6, 7), date(2024, 6, 10)
            db.ingest(
                Batch(
                    source="yf",
                    instruments=(inst,),
                    bars=(Bar("XNAS:ACME", d1, "yfinance", 1208.88, "split_adjusted"),),
                )
            )
            res = db.ingest(
                Batch(
                    source="yf-post-split",
                    replace_windows=(ReplaceWindow("XNAS:ACME", "yfinance", d1, d2),),
                    bars=(
                        Bar("XNAS:ACME", d1, "yfinance", 120.888, "split_adjusted"),
                        Bar("XNAS:ACME", d2, "yfinance", 121.79, "split_adjusted"),
                    ),
                )
            )
            self.assertEqual(res.bars_replaced, 1)
            self.assertEqual(res.bars_upserted, 2)
            ro = ReadStore.open(db_path)
            bars = ro.series("XNAS:ACME", providers=["yfinance"], adjustment="split")
            self.assertAlmostEqual(bars[0].close, 120.888)
            self.assertAlmostEqual(bars[1].close, 121.79)

    def test_p1_regressions_action_dedup_currency_wildcard_and_mixed_latest(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "market.sqlite3"
            db = MarketDB(db_path)
            db.set_source_policy("bars", ["manual", "lse", "yfinance"])
            db.set_source_policy("corporate_actions", ["manual", "yfinance"])
            d1, d2, d3 = date(2026, 6, 1), date(2026, 6, 2), date(2026, 6, 3)

            # P1-1: Same split & dividend reported by two providers must NOT double-count
            db.ingest(
                Batch(
                    source="multi-act",
                    instruments=(
                        Instrument("XPAR:ACME:EUR", "equity", "currency", "EUR", "XPAR", "Acme SA"),
                        Instrument("XLON:DEMO:GBP", "equity", "currency", "GBP", "XLON", "Demo PLC"),
                    ),
                    bars=(
                        Bar("XPAR:ACME:EUR", d1, "euronext", 200.0, "unadjusted", volume=1000.0),
                        Bar("XPAR:ACME:EUR", d2, "euronext", 100.0, "unadjusted", volume=2000.0),
                        Bar("XPAR:ACME:EUR", d3, "euronext", 100.0, "unadjusted", volume=2000.0),
                        # P1-3: Mixed-basis instrument (yfinance history + lse latest)
                        Bar("XLON:DEMO:GBP", d1, "yfinance", 10.0, "split_adjusted"),
                        Bar("XLON:DEMO:GBP", d2, "lse", 10.5, "unadjusted"),
                    ),
                    actions=(
                        CorporateAction("XPAR:ACME:EUR", d2, "split", "manual", ratio_num=2, ratio_den=1),
                        CorporateAction("XPAR:ACME:EUR", d2, "split", "yfinance", ratio_num=2, ratio_den=1),
                        CorporateAction("XPAR:ACME:EUR", d3, "dividend", "manual", amount=2.0, currency="EUR"),
                        CorporateAction("XPAR:ACME:EUR", d3, "dividend", "yfinance", amount=2.0, currency="EUR"),
                    ),
                    points=(
                        # P1-2: Underscore / wildcard isolation in yield_curve
                        Point("UST_PAR:10Y", d2, "treasury", "yield_pct", 0.0415),
                        Point("USTXPAR:10Y", d2, "manual", "yield_pct", 0.0999),
                    ),
                )
            )
            ro = ReadStore.open(db_path)

            # P1-1 check: 200 / 2 = 100.0 (not 50.0); TR return = 1.02 (not 1.04)
            s = ro.series("XPAR:ACME:EUR", providers=["euronext"], adjustment="split")
            self.assertAlmostEqual(s[0].close, 100.0, places=12)
            self.assertAlmostEqual(s[0].volume, 2000.0, places=12)
            tr = ro.series("XPAR:ACME:EUR", providers=["euronext"], adjustment="total_return")
            self.assertAlmostEqual(tr[2].close / tr[1].close, 1.02, places=12)

            # P1-1 cross-currency dividend fails closed
            db.ingest(
                Batch(
                    source="bad-ccy-div",
                    actions=(CorporateAction("XLON:DEMO:GBP", d2, "dividend", "manual", amount=1.0, currency="USD"),),
                )
            )
            with self.assertRaises(ValidationError):
                ro.series("XLON:DEMO:GBP", providers=["lse"], adjustment="total_return")

            # P1-2 check: UST_PAR must NOT match USTXPAR, and "%" must match nothing
            curve, cdate = ro.yield_curve("UST_PAR", d2)
            self.assertEqual(cdate, d2)
            self.assertEqual(curve, {"10Y": 0.0415})
            wild_curve, wild_date = ro.yield_curve("%", d2)
            self.assertEqual(wild_curve, {})
            self.assertIsNone(wild_date)

            # P1-3 check: latest() works on mixed-basis instrument without BasisMismatchError
            latest = ro.latest("XLON:DEMO:GBP")
            self.assertIsNotNone(latest)
            assert latest is not None
            self.assertEqual(latest.provider, "lse")
            self.assertEqual(latest.close, 10.5)
