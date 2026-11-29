"""Tests for canonical CSV store, YAML universe loader, and plugin registry."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date
from pathlib import Path

from eod_market_data import (
    HISTORY_COLS,
    GapFillProvider,
    ProviderRegistry,
    Security,
    load_universe,
    read_history_df,
    series_columns,
    series_matrix,
    upsert_series,
    write_history_df,
)


def _row(d: date, *, isin="US0000000001", bbg="ACME US", ccy="USD", close=100.0, source="yfinance (ACME)"):
    return {
        "Date": d,
        "ISIN": isin,
        "Ticker": "ACME",
        "Bloomberg": bbg,
        "Name": "Acme Corp",
        "Asset class": "Equity",
        "Currency": ccy,
        "Close local": close,
        "FX EUR/Local": 0.9,
        "Close EUR": close * 0.9,
        "Volume": 1000.0,
        "Source": source,
        "Price basis": "",
    }


class StoreTests(unittest.TestCase):
    def test_upsert_and_replace_other_sources_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "market-data-history.csv"
            d1, d2 = date(2026, 9, 7), date(2026, 9, 8)
            count = upsert_series([_row(d1, close=50.0, source="PrimaryFeed")], path)
            self.assertEqual(count, 1)

            # Mutant proof: replace_other_sources=False must NOT overwrite PrimaryFeed's row,
            # while still inserting the empty d2 key.
            upsert_series(
                [
                    _row(d1, close=999.0, source="SecondaryFeed"),
                    _row(d2, close=52.0, source="SecondaryFeed"),
                ],
                path,
                replace_other_sources=False,
            )
            df = read_history_df(path)
            self.assertEqual(list(df.columns), HISTORY_COLS)
            by_date = {r["Date"]: (float(r["Close local"]), r["Source"]) for _, r in df.iterrows()}
            self.assertEqual(by_date[d1], (50.0, "PrimaryFeed"))
            self.assertEqual(by_date[d2], (52.0, "SecondaryFeed"))

            # Same source CAN refresh its own row.
            upsert_series([_row(d1, close=51.0, source="PrimaryFeed")], path, replace_other_sources=False)
            df2 = read_history_df(path)
            by_date2 = {r["Date"]: float(r["Close local"]) for _, r in df2.iterrows()}
            self.assertEqual(by_date2[d1], 51.0)

            # series_columns & series_matrix
            cols = series_columns(["ACME US"], path)
            self.assertEqual(cols["ACME US"], [(d1, 51.0), (d2, 52.0)])
            mat = series_matrix(["ACME US"], path)
            self.assertEqual(mat["2026-09-07"]["ACME US"], 51.0)
            self.assertEqual(mat["2026-09-08"]["ACME US"], 52.0)

    def test_write_guard_blocks_protected_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "protected.csv"

            def refuse(target: Path) -> None:
                raise RuntimeError(f"blocked {target.name}")

            with self.assertRaisesRegex(RuntimeError, "blocked protected.csv"):
                write_history_df(read_history_df(path), path, write_guard=refuse)


class UniverseAndPluginTests(unittest.TestCase):
    def test_load_example_universe(self):
        example = Path(__file__).resolve().parents[1] / "examples" / "universe.yaml"
        cfg = load_universe(example)
        self.assertEqual(cfg.base_currency, "EUR")
        self.assertEqual(cfg.start_date, date(2025, 12, 30))
        self.assertEqual(cfg.ytd_anchor, date(2025, 12, 31))
        self.assertEqual(len(cfg.securities), 3)
        self.assertEqual(cfg.securities[1].lse["tidm"], "DEMO")

    def test_custom_gap_fill_provider_plugin(self):
        class CustomVenueProvider:
            name = "custom-venue"

            def fetch_close(self, security: Security, session: date) -> dict | None:
                if security.isin == "US0000000001":
                    return {"Date": session, "Close": 123.45, "Volume": 10.0, "Source": "CustomVenue"}
                return None

        provider = CustomVenueProvider()
        self.assertIsInstance(provider, GapFillProvider)
        reg = ProviderRegistry()
        reg.register(provider)
        sec = Security("US0000000001", "ACME US", "Acme", "Equity", "USD", "ACME")
        other = Security("DE0000000003", "EURO GR", "Euro", "Equity", "EUR", "EURO.DE")
        self.assertEqual(reg.fill(sec, date(2026, 9, 8))["Close"], 123.45)
        self.assertIsNone(reg.fill(other, date(2026, 9, 8)))
