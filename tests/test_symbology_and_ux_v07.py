"""Synthetic offline tests for v0.7.0 local search, unified QueryService.get, symbology.resolve, and DB-backed CLI UX."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from eod_market_data import Bar, Batch, Identifier, Instrument, MarketDB, Point, QueryService, ReadStore, cli
from eod_market_data.symbology import macro_preset_candidates, resolve, targets_from_instruments


class SymbologyAndUxV07Tests(unittest.TestCase):
    def test_latest_point_applies_field_priority_cutoff_and_provider_preference(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = MarketDB(Path(tmp) / "m.db")
            d1, d2, d3 = date(2025, 1, 1), date(2025, 1, 2), date(2025, 1, 3)
            db.ingest(
                Batch(
                    source="seed",
                    points=(
                        Point("SYN", d1, "a", "nav", 1),
                        Point("SYN", d1, "b", "nav", 2),
                        Point("SYN", d2, "a", "nav", 3),
                        Point("SYN", d3, "c", "yield_pct", 0.04),
                        Point("SYN", d3, "d", "yield_pct", 0.05),
                        Point("AAA/BBB", d1, "a", "fx_rate", 1.25),
                    ),
                )
            )
            db.set_source_policy("nav", ["b", "a"])
            store = ReadStore.open(db.path)
            service = QueryService(store)
            # Field priority comes first, then date, then provider priority on that date.
            self.assertEqual(service.get("SYN")["value"], 3)
            self.assertEqual(service.get("SYN", on=d1)["value"], 2)
            self.assertEqual(service.get("SYN", on=d1, providers=["a", "b"])["value"], 1)
            self.assertEqual(service.get("SYN", providers=["b"])["value"], 2)
            self.assertEqual(service.get("SYN", providers=["d", "c"])["value"], 0.05)
            self.assertEqual(service.get("SYN", providers=[])["status"], "empty")
            self.assertEqual(service.get("SYN", on="2024-12-31")["status"], "empty")
            # An exact series can still supply a stale observation after FX resolution misses.
            self.assertEqual(service.get("AAA/BBB", on="2025-02-01")["value"], 1.25)
            db.set_source_policy("nav", ["missing"])
            with patch.object(store, "_connect", wraps=store._connect) as connect:
                self.assertEqual(service._latest_point("SYN", d1, d1, None)["provider"], "a")
                self.assertEqual(connect.call_count, 1)
                connect.reset_mock()
                self.assertIsNone(service._latest_point("UNKNOWN", d3, None, None))
                self.assertEqual(connect.call_count, 1)

    def test_tokenized_local_search_and_unified_get(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = MarketDB(Path(tmp) / "m.db")
            d1 = date(2026, 12, 1)
            db.ingest(
                Batch(
                    source="seed",
                    instruments=(
                        Instrument(
                            "XAMS:DEUR:EUR", "etf", "currency", "EUR", "XAMS", "Vanguard FTSE All-World UCITS ETF"
                        ),
                        Instrument("XNAS:AAPL:USD", "equity", "currency", "USD", "XNAS", "Apple Inc."),
                    ),
                    identifiers=(Identifier("XAMS:DEUR:EUR", "isin", "IE0000000001"),),
                    bars=(
                        Bar("XAMS:DEUR:EUR", d1, "euronext", 132.5, "unadjusted"),
                        Bar("XNAS:AAPL:USD", d1, "nasdaq", 351.19, "split_adjusted"),
                    ),
                    points=(
                        Point("EUR/USD", d1, "ecb", "fx_rate", 1.0907),
                        Point("UST_PAR:10Y", d1, "treasury", "yield_pct", 0.0506),
                        Point("SWAP_EUR:5Y", d1, "dtcc_sdr", "yield_pct", 0.0329),
                    ),
                )
            )
            ro = ReadStore.open(db.path)
            qs = QueryService(ro)

            # Multi-token name search + ISIN search + friendly point description search
            m_etf = ro.search("Vanguard All-World")
            self.assertEqual([m["id"] for m in m_etf], ["XAMS:DEUR:EUR"])
            m_isin = ro.search("IE0000000001")
            self.assertEqual([m["id"] for m in m_isin], ["XAMS:DEUR:EUR"])
            m_swap = ro.search("EUR swap")
            self.assertEqual([m["id"] for m in m_swap], ["SWAP_EUR:5Y"])

            # Unified get routes across bar, FX, curve, and name
            self.assertAlmostEqual(qs.get("Vanguard All-World")["bar"]["close"], 132.5)
            self.assertAlmostEqual(qs.get("EUR/USD", on=d1)["rate"], 1.0907)
            self.assertAlmostEqual(qs.get("UST_PAR", on=d1)["tenors"]["10Y"], 0.0506)
            self.assertEqual(qs.get("NO_SUCH_COMPANY")["status"], "not_tracked")

    def test_symbology_resolve_isin_lse_disambiguation_and_euronext_mic_filter(self):
        # Mock OpenFIGI returning two LN lines (DUSD USD + DGBP GBP) + unsupported SIX (SW)
        def fake_post(url, payload, **_kw):
            return [
                {
                    "data": [
                        {"exchCode": "LN", "ticker": "DUSD", "name": "VANG FTSE AW USDA", "securityType": "ETP"},
                        {"exchCode": "LN", "ticker": "DGBP", "name": "VANG FTSE AW USDA", "securityType": "ETP"},
                        {"exchCode": "SW", "ticker": "DCHF", "name": "VANG FTSE AW USDA", "securityType": "ETP"},
                    ]
                }
            ]

        def fake_get(url, **_kw):
            if "searchJSON" in url:
                return json.dumps(
                    [
                        {
                            "isin": "IE0000000001",
                            "mic": "XAMS",
                            "label": "<a href='/en/product/etfs/IE0000000001-XAMS'>DEUR</a>",
                        },
                        {"isin": "IE0000000001", "mic": "ETFP", "label": "DEUR ETFP"},
                    ]
                ).encode("utf-8")
            if "tidm=DUSD" in url:
                return json.dumps(
                    {
                        "data": {
                            "isinCode": "IE0000000001",
                            "sedol": "0000001",
                            "segmentCode": "EUET",
                            "currency": "USD",
                            "typology": "ETF",
                            "description": "VANG FTSE AW USD",
                        }
                    }
                ).encode("utf-8")
            if "tidm=DGBP" in url:
                return json.dumps(
                    {
                        "data": {
                            "isinCode": "IE0000000001",
                            "sedol": "0000002",
                            "segmentCode": "EUE2",
                            "currency": "GBP",
                            "typology": "ETF",
                            "description": "VANG FTSE AW GBP",
                        }
                    }
                ).encode("utf-8")
            return b"[]"

        cands = resolve("IE0000000001", get_bytes=fake_get, post_json=fake_post)
        by_id = {c.instrument_id: c for c in cands}
        self.assertIn("XLON:DUSD:USD", by_id)
        self.assertIn("XLON:DGBP:GBP", by_id)
        self.assertIn("XAMS:IE0000000001:EUR", by_id)
        # ETFP is not in EURONEXT_MICS -> marked unfetchable
        self.assertEqual(by_id["ETFP:IE0000000001:EUR"].fetchable_by, ())
        # Currency filter picks EUR cleanly without cryptic flags
        eur_only = resolve("IE0000000001", currency="EUR", get_bytes=fake_get, post_json=fake_post)
        fetchable_eur = [c for c in eur_only if c.fetchable_by]
        self.assertEqual(len(fetchable_eur), 1)
        self.assertEqual(fetchable_eur[0].mic, "XAMS")

    def test_db_backed_macro_preset_and_sync_without_config(self):
        self.assertGreaterEqual(len(macro_preset_candidates()), 10)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "macro.db"
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = cli.main(["init", "--db", str(db_path), "--preset", "macro"])
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertEqual(out["preset"], "macro")
            self.assertGreaterEqual(out["instruments"], 10)

            ro = ReadStore.open(db_path)
            tmap = targets_from_instruments(ro.list_instruments())
            self.assertIn("treasury", tmap)
            self.assertIn("dtcc_sdr", tmap)
            self.assertIn("eia_spot", tmap)

            # sync --dry-run works with NO --config flag!
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = cli.main(
                    ["sync", "--db", str(db_path), "--start", "2026-12-01", "--end", "2026-12-01", "--dry-run"]
                )
            self.assertEqual(rc, 0)
            sync_out = json.loads(buf.getvalue())
            self.assertIn("treasury", sync_out["sources"])
            self.assertTrue(sync_out["sources"]["treasury"]["dry_run"])
