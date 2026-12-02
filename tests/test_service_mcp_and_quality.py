"""Tests for Slice 2: QueryService, MCP registration, exporters, quality reconciliation, and legacy CSV bridge."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date
from pathlib import Path

from eod_market_data import Bar, Batch, Identifier, Instrument, MarketDB, Point, ReadStore
from eod_market_data.exporters import export_csv, export_json
from eod_market_data.legacy_csv import export_legacy_csv, import_legacy_csv
from eod_market_data.mcp_server import READ_ONLY_ANNOTATIONS, register
from eod_market_data.quality import check_db
from eod_market_data.service import QueryService, execute_safe


class _FakeMcpServer:
    def __init__(self) -> None:
        self.tools: dict[str, dict] = {}

    def tool(self, *, name: str, description: str, annotations: dict | None = None):
        def _wrap(fn):
            self.tools[name] = {"fn": fn, "description": description, "annotations": annotations}
            return fn

        return _wrap


class ServiceMcpQualityTests(unittest.TestCase):
    def _build_db(self, root: Path) -> Path:
        db_path = root / "market.sqlite3"
        db = MarketDB(db_path)
        db.set_source_policy("bars", ["manual", "lse", "yfinance"])
        d1, d2 = date(2026, 9, 7), date(2026, 9, 8)
        db.ingest(
            Batch(
                source="seed",
                instruments=(
                    Instrument("XLON:DEMO:GBP", "equity", "currency", "GBP", "XLON", "Demo PLC"),
                    Instrument("XNAS:ACME", "equity", "currency", "USD", "XNAS", "Acme Corp"),
                ),
                identifiers=(
                    Identifier("XLON:DEMO:GBP", "isin", "GB0000000002"),
                    Identifier("XNAS:ACME", "isin", "US0000000001"),
                ),
                bars=(
                    Bar("XLON:DEMO:GBP", d1, "lse", 10.0, "unadjusted"),
                    Bar("XLON:DEMO:GBP", d2, "lse", 10.5, "unadjusted"),
                    Bar("XNAS:ACME", d1, "yfinance", 100.0, "split_adjusted", 99.0, 101.0, 98.5, 1000.0),
                    Bar("XNAS:ACME", d2, "yfinance", 102.0, "split_adjusted", 101.0, 103.0, 100.0, 1200.0),
                ),
                points=(
                    Point("EUR/USD", d2, "twelvedata", "fx_rate", 1.25),
                    Point("UST_PAR:10Y", d2, "treasury", "yield_pct", 0.0415),
                ),
            )
        )
        return db_path

    def test_query_service_pagination_and_mcp_register(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = self._build_db(Path(tmp))
            svc = QueryService(ReadStore.open(db_path), max_points=50)

            page1 = svc.list_instruments(limit=1)
            self.assertEqual(page1["total"], 2)
            self.assertEqual(len(page1["instruments"]), 1)
            self.assertIsNotNone(page1["next_cursor"])
            page2 = svc.list_instruments(limit=1, cursor=page1["next_cursor"])
            self.assertEqual(len(page2["instruments"]), 1)
            self.assertIsNone(page2["next_cursor"])

            # Closed error envelope on unknown instrument
            err = execute_safe(svc.get_latest, "NO_SUCH")
            self.assertFalse(err["ok"])
            self.assertEqual(err["error"]["code"], "instrument_not_found")

            # MCP register mounts 11 read-only tools with annotations
            fake = _FakeMcpServer()
            names = register(fake, svc)
            self.assertEqual(len(names), 11)
            for name in names:
                self.assertEqual(fake.tools[name]["annotations"], READ_ONLY_ANNOTATIONS)

            fx_resp = fake.tools["eod_get_fx_rate"]["fn"]("USD", "EUR", "2026-09-08")
            self.assertTrue(fx_resp["ok"])
            self.assertAlmostEqual(fx_resp["data"]["rate"], 0.8)

            fx_batch = fake.tools["eod_get_fx_rates"]["fn"](["EUR/USD", "USD/EUR", "GBP/GBP"], "2026-09-08")
            self.assertTrue(fx_batch["ok"])
            self.assertAlmostEqual(fx_batch["data"]["rates"]["EUR/USD"]["rate"], 1.25)
            self.assertAlmostEqual(fx_batch["data"]["rates"]["USD/EUR"]["rate"], 0.8)
            self.assertAlmostEqual(fx_batch["data"]["rates"]["GBP/GBP"]["rate"], 1.0)

            lat_batch = fake.tools["eod_get_latest_batch"]["fn"](["XLON:DEMO:GBP", "XNAS:ACME", "NO_SUCH"])
            self.assertTrue(lat_batch["ok"])
            self.assertAlmostEqual(lat_batch["data"]["items"]["XLON:DEMO:GBP"]["bar"]["close"], 10.5)
            self.assertAlmostEqual(lat_batch["data"]["items"]["XNAS:ACME"]["bar"]["close"], 102.0)
            self.assertEqual(lat_batch["data"]["missing"], ["NO_SUCH"])

            pts_resp = fake.tools["eod_get_points"]["fn"]("UST_PAR:10Y", "yield_pct")
            self.assertTrue(pts_resp["ok"])
            self.assertAlmostEqual(pts_resp["data"]["points"][0]["value"], 0.0415)

            yc_resp = fake.tools["eod_get_yield_curve"]["fn"]("UST_PAR", "2026-09-08")
            self.assertTrue(yc_resp["ok"])
            self.assertAlmostEqual(yc_resp["data"]["tenors"]["10Y"], 0.0415)

    def test_quality_catches_provider_divergence_and_large_jump(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "market.sqlite3"
            db = MarketDB(db_path)
            d1, d2 = date(2026, 9, 7), date(2026, 9, 8)
            db.ingest(
                Batch(
                    source="bad",
                    instruments=(Instrument("XLON:DEMO:GBP", "equity", "currency", "GBP", "XLON", "Demo"),),
                    bars=(
                        Bar("XLON:DEMO:GBP", d1, "lse", 10.0, "unadjusted"),
                        Bar("XLON:DEMO:GBP", d2, "lse", 20.0, "unadjusted"),  # +100% unannotated jump
                        Bar("XLON:DEMO:GBP", d2, "euronext", 10.2, "unadjusted"),  # diverges from lse
                    ),
                )
            )
            report = check_db(ReadStore.open(db_path), as_of=date(2026, 9, 9), base_currency="EUR")
            self.assertFalse(report["ok"])
            kinds = {f["kind"] for f in report["findings"]}
            self.assertIn("provider_divergence", kinds)
            self.assertIn("large_price_jump", kinds)
            self.assertIn("missing_fx", kinds)

    def test_exporters_and_legacy_csv_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = self._build_db(root)
            ro = ReadStore.open(db_path)

            csv_out = root / "bars.csv"
            json_out = root / "bars.json"
            self.assertEqual(export_csv(ro, csv_out), 4)
            self.assertEqual(export_json(ro, json_out), 4)
            parsed = json.loads(json_out.read_text())
            self.assertEqual(len(parsed), 4)

            legacy_out = root / "legacy.csv"
            self.assertEqual(export_legacy_csv(ro, legacy_out, base_currency="EUR"), 4)
            db2_path = root / "reimported.sqlite3"
            db2 = MarketDB(db2_path)
            res = import_legacy_csv(db2, legacy_out)
            self.assertEqual(res.bars_upserted, 4)
