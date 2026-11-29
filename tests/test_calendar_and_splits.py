"""Tests for multi-venue exchange calendars and split-event adjustment helpers."""

from __future__ import annotations

import unittest
from datetime import UTC, date, datetime

from eod_market_data import calendar, splits


class CalendarTests(unittest.TestCase):
    def test_calendar_of_maps_venues_and_fallbacks(self):
        self.assertEqual(calendar.calendar_of("yfinance (ACME)", "ACME"), "XNYS")
        self.assertEqual(calendar.calendar_of("yfinance (DEMO.L)", "DEMO.L"), "XLON")
        self.assertEqual(calendar.calendar_of("yfinance (DEMO.DE)", "DEMO.DE"), "XETR")
        self.assertEqual(calendar.calendar_of("yfinance (0001.HK)", "0001.HK"), "XHKG")
        self.assertEqual(calendar.calendar_of("yfinance (0001.KS)", "0001.KS"), "XKRX")
        self.assertEqual(calendar.calendar_of("yfinance (ATH.AT)", "ATH.AT"), "XATH")
        self.assertEqual(calendar.calendar_of("Börse Frankfurt (XFRA)", ""), "XFRA")
        self.assertEqual(calendar.calendar_of("AIX (DEMO)", None), "AIXK")
        self.assertIsNone(calendar.calendar_of("Unknown", "DEMO.ZZ"))

    def test_athens_calendar_does_not_inherit_us_labor_day(self):
        # 2026-09-07 is US Labor Day (XNYS closed) but an active Athens session (XATH open).
        labor_day = date(2026, 9, 7)
        self.assertFalse(calendar.is_session_for("XNYS", labor_day))
        self.assertTrue(calendar.is_session_for("XATH", labor_day))
        # Greek Independence Day (25 Mar) is closed in Athens.
        self.assertFalse(calendar.is_session_for("XATH", date(2026, 3, 25)))
        self.assertEqual(calendar.expected_session_for_listing("", "ATH.AT", date(2026, 9, 8)), labor_day)

    def test_completed_reporting_day_cutoff(self):
        # 16:00 NY (20:00 UTC in EDT) -> previous weekday; 18:00 NY (22:00 UTC) -> same weekday.
        before = datetime(2026, 9, 8, 20, 0, tzinfo=UTC)
        after = datetime(2026, 9, 8, 22, 0, tzinfo=UTC)
        self.assertEqual(calendar.completed_reporting_day(before), date(2026, 9, 7))
        self.assertEqual(calendar.completed_reporting_day(after), date(2026, 9, 8))

    def test_stoxx_calendar(self):
        self.assertEqual(calendar.stoxx_session(date(2026, 1, 1)), date(2025, 12, 31))
        self.assertTrue(calendar.stoxx_complete(date(2026, 9, 8), datetime(2026, 9, 8, 19, 0, tzinfo=UTC)))
        self.assertFalse(calendar.stoxx_complete(date(2026, 9, 8), datetime(2026, 9, 8, 17, 0, tzinfo=UTC)))


class SplitTests(unittest.TestCase):
    def test_parse_split_factor_and_cumulative_divisors(self):
        self.assertEqual(splits.parse_split_factor("yfinance (ACME)"), 1.0)
        self.assertEqual(splits.parse_split_factor("yfinance (ACME); split event 10"), 10.0)
        self.assertEqual(splits.parse_split_factor("yfinance (ACME); split event 10 (adjusted)"), 1.0)
        self.assertEqual(splits.parse_split_factor("yfinance (ACME); split event 2 (same-unit)"), 1.0)

        dates = [date(2026, 1, 2), date(2026, 1, 5), date(2026, 1, 6)]
        sources = ["yfinance (ACME)", "yfinance (ACME); split event 4", "yfinance (ACME)"]
        divs = splits.cumulative_split_divisors(dates, sources)
        self.assertEqual(list(divs), [4.0, 1.0, 1.0])
        self.assertTrue(splits.has_unadjusted_split(sources))
        self.assertFalse(splits.has_unadjusted_split(["yfinance (ACME); split event 4 (adjusted)"]))

        # Multi-split chaining and unsorted input
        unsorted_dates = [date(2026, 3, 1), date(2026, 1, 1), date(2026, 2, 1)]
        unsorted_sources = ["yfinance (ACME); split event 3", "yfinance (ACME)", "yfinance (ACME); split event 2"]
        chained = splits.cumulative_split_divisors(unsorted_dates, unsorted_sources)
        self.assertEqual(list(chained), [6.0, 3.0, 1.0])
        with self.assertRaisesRegex(ValueError, "same length"):
            splits.cumulative_split_divisors([date(2026, 1, 1)], [])
