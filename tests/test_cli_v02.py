"""End-to-end tests for Slice 4: JSON/YAML config loader and unified v0.2 CLI."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from eod_market_data import Bar, Batch, MarketDB, cli
from eod_market_data.config import load_config


class CliV02Tests(unittest.TestCase):
    def test_init_check_export_snapshot_and_sync_dry_run(self):
        example = Path(__file__).resolve().parents[1] / "examples" / "universe.json"
        cfg = load_config(example)
        self.assertEqual(len(cfg.instruments), 3)
        self.assertIn("euronext", cfg.targets_by_source)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "market.sqlite3"
            snap_path = root / "snap.sqlite3"
            csv_path = root / "out.csv"

            # 1. init
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = cli.main(["init", "--db", str(db_path), "--config", str(example)])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(buf.getvalue())["instruments"], 3)

            # Seed one bar so export/check/snapshot have data
            db = MarketDB(db_path)
            db.ingest(
                Batch(
                    source="seed",
                    bars=(Bar("XPAR:EURO:EUR", date(2026, 9, 18), "euronext", 80.47, "unadjusted", volume=1000.0),),
                )
            )

            # 2. inspect
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = cli.main(["inspect", "--store", str(db_path)])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(buf.getvalue())["bars"], 1)

            # 3. sync --dry-run
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = cli.main(
                    [
                        "sync",
                        "--db",
                        str(db_path),
                        "--config",
                        str(example),
                        "--start",
                        "2026-09-17",
                        "--end",
                        "2026-09-18",
                        "--dry-run",
                    ]
                )
            self.assertEqual(rc, 0)
            sync_out = json.loads(buf.getvalue())
            self.assertTrue(sync_out["sources"]["euronext"]["dry_run"])

            # 4. export
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = cli.main(["export", "--db", str(db_path), "--out", str(csv_path)])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(buf.getvalue())["exported_rows"], 1)
            self.assertTrue(csv_path.exists())

            # 5. snapshot & inspect --snapshot
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = cli.main(["snapshot", "--db", str(db_path), "--out", str(snap_path)])
            self.assertEqual(rc, 0)
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = cli.main(["inspect", "--store", str(snap_path), "--snapshot"])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(buf.getvalue())["bars"], 1)

            # 6. check
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = cli.main(["check", "--db", str(db_path), "--as-of", "2026-09-19"])
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(buf.getvalue())["ok"])
