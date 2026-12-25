"""Synthetic tests for v0.13.0 Slice 1: split-adjusted latest, pure-SQL search, calendar bounds, and Dockerfile."""

from __future__ import annotations

import logging
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

from eod_market_data import (
    Bar,
    Batch,
    CorporateAction,
    Identifier,
    Instrument,
    MarketDB,
    Point,
    QueryService,
    ReadStore,
)
from eod_market_data.calendars import ExchangeCalendarsAdapter, WeekdaySessionCalendar
from eod_market_data.models import ValidationError

REPO_ROOT = Path(__file__).resolve().parents[1]


class SplitAdjustedLatestTests(unittest.TestCase):
    def test_latest_and_service_get_latest_apply_split_adjustment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = MarketDB(Path(tmp) / "m.db")
            d1 = date(2025, 1, 2)
            d2 = date(2025, 1, 6)
            d3 = date(2025, 2, 3)
            db.ingest(
                Batch(
                    source="seed",
                    instruments=(
                        Instrument("XNYS:SYN1:USD", "equity", "currency", "USD", "XNYS", "Synth One Corp"),
                        Instrument("XNYS:SYN2:USD", "equity", "currency", "USD", "XNYS", "Synth Two Corp"),
                        Instrument("XLON:MIX1:GBP", "equity", "currency", "GBP", "XLON", "Synth Mixed Basis"),
                    ),
                    bars=(
                        Bar(
                            "XNYS:SYN1:USD",
                            d1,
                            "manual",
                            200.0,
                            "unadjusted",
                            open=196.0,
                            high=204.0,
                            low=192.0,
                            volume=1000.0,
                        ),
                        Bar("XNYS:SYN1:USD", d2, "manual", 100.0, "unadjusted", volume=2000.0),
                        Bar("XNYS:SYN1:USD", d3, "manual", 50.0, "unadjusted", volume=4000.0),
                        # SYN2 has only a pre-split bar (e.g. halted/stale) before a 4:1 split on d2
                        Bar("XNYS:SYN2:USD", d1, "manual", 400.0, "unadjusted", volume=500.0),
                        # MIX1 has an older unadjusted bar and a newer split_adjusted bar
                        Bar("XLON:MIX1:GBP", d1, "alt", 20.0, "unadjusted", volume=100.0),
                        Bar("XLON:MIX1:GBP", d2, "lse", 10.5, "split_adjusted", volume=200.0),
                    ),
                    actions=(
                        CorporateAction("XNYS:SYN1:USD", d2, "split", "manual", ratio_num=2, ratio_den=1),
                        CorporateAction("XNYS:SYN1:USD", d3, "split", "manual", ratio_num=2, ratio_den=1),
                        CorporateAction("XNYS:SYN2:USD", d2, "split", "manual", ratio_num=4, ratio_den=1),
                    ),
                )
            )
            ro = ReadStore.open(db.path)
            svc = QueryService(ro)

            # Pre-split latest(on=d1) matches series(..., adjustment="split") across 2x * 2x = 4x splits
            series_d1 = ro.series("XNYS:SYN1:USD", end=d1, adjustment="split")[0]
            latest_d1 = ro.latest("XNYS:SYN1:USD", on=d1)
            self.assertIsNotNone(latest_d1)
            assert latest_d1 is not None
            self.assertAlmostEqual(latest_d1.open or 0.0, series_d1.open or 0.0, places=12)
            self.assertAlmostEqual(latest_d1.high or 0.0, series_d1.high or 0.0, places=12)
            self.assertAlmostEqual(latest_d1.low or 0.0, series_d1.low or 0.0, places=12)
            self.assertAlmostEqual(latest_d1.close, 50.0, places=12)
            self.assertAlmostEqual(latest_d1.close, series_d1.close, places=12)
            self.assertAlmostEqual(latest_d1.volume or 0.0, 4000.0, places=12)
            self.assertAlmostEqual(latest_d1.volume or 0.0, series_d1.volume or 0.0, places=12)
            self.assertEqual(latest_d1.adjustment_mode, "split")

            # as_traded returns unadjusted prices and volume
            raw_d1 = ro.latest("XNYS:SYN1:USD", on=d1, adjustment="as_traded")
            self.assertIsNotNone(raw_d1)
            assert raw_d1 is not None
            self.assertAlmostEqual(raw_d1.close, 200.0, places=12)
            self.assertAlmostEqual(raw_d1.volume or 0.0, 1000.0, places=12)
            self.assertEqual(raw_d1.adjustment_mode, "as_traded")

            # QueryService.get_latest forwards adjustment and reports it truthfully
            svc_split = svc.get_latest("XNYS:SYN1:USD", on=d1)
            self.assertEqual(svc_split["adjustment"], "split")
            self.assertAlmostEqual(svc_split["bar"]["close"], 50.0, places=12)
            self.assertAlmostEqual(svc_split["bar"]["volume"], 4000.0, places=12)

            svc_raw = svc.get_latest("XNYS:SYN1:USD", on=d1, adjustment="as_traded")
            self.assertEqual(svc_raw["adjustment"], "as_traded")
            self.assertAlmostEqual(svc_raw["bar"]["close"], 200.0, places=12)
            self.assertAlmostEqual(svc_raw["bar"]["volume"], 1000.0, places=12)

            # QueryService.get(..., on=d1) benefits automatically
            got = svc.get("XNYS:SYN1:USD", on=d1)
            self.assertEqual(got["status"], "ok")
            self.assertEqual(got["adjustment"], "split")
            self.assertAlmostEqual(got["bar"]["close"], 50.0, places=12)

            # Mixed-basis instrument latest() does not raise BasisMismatchError
            mixed = ro.latest("XLON:MIX1:GBP")
            self.assertIsNotNone(mixed)
            assert mixed is not None
            self.assertEqual(mixed.provider, "lse")
            self.assertEqual(mixed.basis, "split_adjusted")
            self.assertAlmostEqual(mixed.close, 10.5, places=12)

            # latest_batch() and QueryService.get_latest_batch() split-adjust too
            found, missing = ro.latest_batch(["XNYS:SYN2:USD", "XLON:MIX1:GBP", "NO_SUCH"])
            self.assertEqual(missing, ["NO_SUCH"])
            syn2_bar = found["XNYS:SYN2:USD"][1]
            self.assertIsNotNone(syn2_bar)
            assert syn2_bar is not None
            self.assertAlmostEqual(syn2_bar.close, 100.0, places=12)
            self.assertAlmostEqual(syn2_bar.volume or 0.0, 2000.0, places=12)

            found_raw, _ = ro.latest_batch(["XNYS:SYN2:USD"], adjustment="as_traded")
            syn2_raw = found_raw["XNYS:SYN2:USD"][1]
            assert syn2_raw is not None
            self.assertAlmostEqual(syn2_raw.close, 400.0, places=12)

            batch_resp = svc.get_latest_batch(["XNYS:SYN2:USD"])
            self.assertEqual(batch_resp["items"]["XNYS:SYN2:USD"]["adjustment"], "split")
            self.assertAlmostEqual(batch_resp["items"]["XNYS:SYN2:USD"]["bar"]["close"], 100.0, places=12)

            # Unsupported adjustment fails closed
            with self.assertRaises(ValidationError):
                ro.latest("XNYS:SYN1:USD", adjustment="invalid")
            with self.assertRaises(ValidationError):
                ro.latest_batch(["XNYS:SYN1:USD"], adjustment="invalid")


class ExchangeCalendarsBoundsAndDecouplingTests(unittest.TestCase):
    def test_out_of_bounds_past_last_and_before_first_session(self) -> None:
        ad = ExchangeCalendarsAdapter()
        fb = WeekdaySessionCalendar()

        # XBOM / XNSE (last_session=2026-12-31) at 2027-01-04 (Monday) and 2027-01-02 (Saturday)
        for mic in ("XBOM", "XNSE"):
            self.assertTrue(ad.is_session(mic, date(2027, 1, 4)))
            self.assertFalse(ad.is_session(mic, date(2027, 1, 2)))
            self.assertEqual(ad.session_close_utc(mic, date(2027, 1, 4)), fb.session_close_utc(mic, date(2027, 1, 4)))
            self.assertEqual(ad.expected_session(mic, date(2027, 1, 5)), date(2027, 1, 4))

        # XNYS at 2028-01-10 (Monday) and before first_session (1990-01-02)
        self.assertTrue(ad.is_session("XNYS", date(2028, 1, 10)))
        self.assertFalse(ad.is_session("XNYS", date(2028, 1, 9)))
        self.assertEqual(
            ad.session_close_utc("XNYS", date(2028, 1, 10)), fb.session_close_utc("XNYS", date(2028, 1, 10))
        )
        self.assertEqual(ad.expected_session("XNYS", date(2028, 1, 10)), date(2028, 1, 7))

        early = date(1990, 1, 2)
        self.assertTrue(ad.is_session("XBOM", early))
        self.assertEqual(ad.session_close_utc("XBOM", early), fb.session_close_utc("XBOM", early))
        self.assertEqual(ad.expected_session("XBOM", early), date(1990, 1, 1))

    def test_sessions_in_range_straddling_bounds_splices_cleanly(self) -> None:
        ad = ExchangeCalendarsAdapter()
        fb = WeekdaySessionCalendar()

        # Straddle XBOM last_session (2026-12-31) into Jan 2027
        cal = ad._get_cal("XBOM")
        self.assertIsNotNone(cal)
        first_d = cal.first_session.date()
        last_d = cal.last_session.date()

        straddle_tail = ad.sessions_in_range("XBOM", date(2026, 12, 28), date(2027, 1, 5))
        self.assertEqual(straddle_tail, sorted(set(straddle_tail)))
        self.assertIn(date(2026, 12, 31), straddle_tail)
        self.assertIn(date(2027, 1, 4), straddle_tail)
        self.assertIn(date(2027, 1, 5), straddle_tail)
        self.assertNotIn(date(2027, 1, 2), straddle_tail)  # Saturday
        self.assertNotIn(date(2027, 1, 3), straddle_tail)  # Sunday

        # Straddle before first_session
        head_start = first_d - timedelta(days=5)
        head_end = first_d + timedelta(days=5)
        straddle_head = ad.sessions_in_range("XBOM", head_start, head_end)
        self.assertEqual(straddle_head, sorted(set(straddle_head)))
        self.assertIn(first_d, straddle_head)
        expected_head_prefix = fb.sessions_in_range("XBOM", head_start, first_d - timedelta(days=1))
        for d in expected_head_prefix:
            self.assertIn(d, straddle_head)

        # Completely past last_session
        all_past = ad.sessions_in_range("XNYS", date(2028, 1, 7), date(2028, 1, 10))
        self.assertEqual(all_past, [date(2028, 1, 7), date(2028, 1, 10)])
        self.assertEqual(ad.sessions_in_range("XBOM", last_d + timedelta(days=5), last_d + timedelta(days=2)), [])

    def test_warning_logged_once_per_mic_and_boundary(self) -> None:
        ad = ExchangeCalendarsAdapter()
        with self.assertLogs("eod_market_data.calendars", level=logging.WARNING) as cm:
            ad.is_session("XBOM", date(2027, 1, 4))
            ad.is_session("XBOM", date(2027, 1, 5))
            ad.expected_session("XBOM", date(2027, 1, 6))
            ad.is_session("XBOM", date(1990, 1, 2))
            ad.is_session("XBOM", date(1990, 1, 3))
        # Exactly two warnings: one for ("XBOM", "after_last") and one for ("XBOM", "before_first")
        self.assertEqual(len(cm.records), 2)

    def test_calendars_module_does_not_import_legacy_calendar(self) -> None:
        code = (
            "import sys\n"
            "from datetime import date\n"
            "from eod_market_data.calendars import ExchangeCalendarsAdapter\n"
            "res = ExchangeCalendarsAdapter().is_session('XATH', date(2026, 6, 1))\n"
            "assert isinstance(res, bool)\n"
            "assert 'eod_market_data.calendar' not in sys.modules, "
            "'eod_market_data.calendar must not be imported by calendars.py'\n"
            "print('OK', res)\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=f"stdout={proc.stdout!r} stderr={proc.stderr!r}")
        self.assertIn("OK", proc.stdout)


class PureSqlSearchTests(unittest.TestCase):
    def test_search_behavior_and_explain_query_plan_no_table_scans(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = MarketDB(Path(tmp) / "m.db")
            d1 = date(2025, 1, 2)
            d2 = date(2025, 1, 3)
            db.ingest(
                Batch(
                    source="seed",
                    instruments=(
                        Instrument("XAMS:SYNA:EUR", "etf", "currency", "EUR", "XAMS", "Synth Global Alpha ETF"),
                        Instrument("XNYS:SYNB:USD", "equity", "currency", "USD", "XNYS", "Synth Beta 100% Corp"),
                        Instrument("XLON:SYNC:GBP", "equity", "currency", "GBP", "XLON", "Synth Gamma_Under Ltd"),
                    ),
                    identifiers=(
                        Identifier("XAMS:SYNA:EUR", "isin", "ZZ0000000001"),
                        Identifier("XAMS:SYNA:EUR", "ticker", "SYNA"),
                        Identifier("XNYS:SYNB:USD", "isin", "ZZ0000000002"),
                    ),
                    bars=(
                        Bar("XAMS:SYNA:EUR", d1, "euronext", 100.0, "unadjusted"),
                        Bar("XAMS:SYNA:EUR", d2, "euronext", 101.0, "unadjusted"),
                        Bar("XNYS:SYNB:USD", d1, "nasdaq", 50.0, "split_adjusted"),
                    ),
                    points=(
                        Point("EUR/USD", d1, "ecb", "fx_rate", 1.10),
                        Point("EUR/USD", d2, "ecb", "fx_rate", 1.12),
                        Point("SWAP_EUR:5Y", d1, "dtcc_sdr", "yield_pct", 0.031),
                        Point("SWAP_EUR:10Y", d2, "dtcc_sdr", "yield_pct", 0.034),
                        Point("UST_PAR:10Y", d1, "treasury", "yield_pct", 0.045),
                    ),
                )
            )
            ro = ReadStore.open(db.path)

            # Behavioral checks: id, name, identifier, case-insensitivity, wildcard escaping, points, limit
            m_name = ro.search("synth alpha")
            self.assertEqual([m["id"] for m in m_name], ["XAMS:SYNA:EUR"])
            self.assertEqual(m_name[0]["record_type"], "instrument")
            self.assertEqual(m_name[0]["min_date"], "2025-01-02")
            self.assertEqual(m_name[0]["max_date"], "2025-01-03")
            self.assertEqual(m_name[0]["price_unit"], "currency")

            m_isin = ro.search("zz0000000001")
            self.assertEqual([m["id"] for m in m_isin], ["XAMS:SYNA:EUR"])

            m_pct = ro.search("100%")
            self.assertEqual([m["id"] for m in m_pct], ["XNYS:SYNB:USD"])

            m_under = ro.search("gamma_under")
            self.assertEqual([m["id"] for m in m_under], ["XLON:SYNC:GBP"])
            self.assertIsNone(m_under[0]["min_date"])

            m_swap = ro.search("eur swap")
            self.assertEqual([m["id"] for m in m_swap], ["SWAP_EUR:10Y", "SWAP_EUR:5Y"])
            self.assertEqual(m_swap[0]["record_type"], "point")
            self.assertEqual(m_swap[0]["kind"], "rate")
            self.assertEqual(m_swap[0]["field"], "yield_pct")

            m_fx = ro.search("fx rate eur/usd")
            self.assertEqual([m["id"] for m in m_fx], ["EUR/USD"])
            self.assertEqual(m_fx[0]["kind"], "fx")
            self.assertEqual(m_fx[0]["min_date"], "2025-01-02")
            self.assertEqual(m_fx[0]["max_date"], "2025-01-03")

            m_lim = ro.search("synth", limit=2)
            self.assertEqual([m["id"] for m in m_lim], ["XAMS:SYNA:EUR", "XLON:SYNC:GBP"])
            self.assertEqual(ro.search("   "), [])

            # EXPLAIN QUERY PLAN check on every SQL statement executed by ReadStore.search()
            traced_sql: list[str] = []
            orig_connect = ro._connect

            def traced_connect() -> sqlite3.Connection:
                conn = orig_connect()
                conn.set_trace_callback(traced_sql.append)
                return conn

            ro._connect = traced_connect  # type: ignore[method-assign]
            try:
                res = ro.search("eur")
                self.assertTrue(len(res) >= 3)
            finally:
                ro._connect = orig_connect  # type: ignore[method-assign]

            self.assertTrue(traced_sql, "Expected ReadStore.search to execute SQL queries")
            with closing(ro._connect()) as conn:
                for sql in traced_sql:
                    if not sql.lstrip().upper().startswith(("SELECT", "WITH")):
                        continue
                    plan_rows = conn.execute(f"EXPLAIN QUERY PLAN {sql}").fetchall()
                    plan_text = "\n".join(str(tuple(r)) for r in plan_rows)
                    self.assertNotIn("SCAN eod_points", plan_text, msg=f"Full scan on eod_points:\n{sql}\n{plan_text}")
                    self.assertNotIn("SCAN eod_bars", plan_text, msg=f"Full scan on eod_bars:\n{sql}\n{plan_text}")


class DockerfileCalendarsTests(unittest.TestCase):
    def test_dockerfile_installs_and_smoke_imports_calendars(self) -> None:
        text = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("--extra mcp --extra centralbank --extra frankfurt --extra calendars", text)
        self.assertIn("import eod_market_data.mcp_app, centralbank_data, websockets, exchange_calendars", text)
