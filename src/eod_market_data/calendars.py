"""SessionCalendar protocol: stdlib weekday+close-time core and lazy [calendars] adapter."""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from typing import Any, Protocol, runtime_checkable
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

# (IANA timezone or fixed UTC offset, local close time) for core intraday guards
VENUE_CLOSE_TIMES: dict[str, tuple[str | tzinfo, time]] = {
    "XNYS": ("America/New_York", time(16, 0)),
    "XNAS": ("America/New_York", time(16, 0)),
    "XLON": ("Europe/London", time(16, 30)),
    "XHKG": (timezone(timedelta(hours=8)), time(16, 0)),
    "XPAR": ("Europe/Paris", time(17, 30)),
    "XAMS": ("Europe/Amsterdam", time(17, 30)),
    "XBRU": ("Europe/Brussels", time(17, 30)),
    "XLIS": ("Europe/London", time(16, 30)),
    "XMIL": ("Europe/Rome", time(17, 30)),
    "XDUB": ("Europe/Dublin", time(16, 30)),
    "XOSL": ("Europe/Oslo", time(16, 20)),
    "XATH": ("Europe/Athens", time(17, 20)),
    "XETR": ("Europe/Berlin", time(17, 30)),
    "XFRA": ("Europe/Berlin", time(17, 30)),
    "XSWX": ("Europe/Zurich", time(17, 30)),
    "XTKS": ("Asia/Tokyo", time(15, 30)),
    "XTSE": ("America/Toronto", time(16, 0)),
    "XASX": ("Australia/Sydney", time(16, 0)),
    "XKRX": (timezone(timedelta(hours=9)), time(15, 30)),
    "XNSE": (timezone(timedelta(hours=5, minutes=30)), time(15, 30)),
    "XBOM": (timezone(timedelta(hours=5, minutes=30)), time(15, 30)),
    "XTAI": (timezone(timedelta(hours=8)), time(13, 30)),
    "XTAF": (timezone(timedelta(hours=8)), time(13, 45)),
    "XHKF": (timezone(timedelta(hours=8)), time(16, 30)),
    "XSES": (timezone(timedelta(hours=8)), time(17, 0)),
    "XSGE": (timezone(timedelta(hours=8)), time(15, 0)),
    "XINE": (timezone(timedelta(hours=8)), time(15, 0)),
    "XZCE": (timezone(timedelta(hours=8)), time(15, 0)),
    "BVMF": ("America/Sao_Paulo", time(17, 0)),
}


@runtime_checkable
class SessionCalendar(Protocol):
    """Minimal venue session calendar protocol."""

    def is_session(self, mic: str, d: date) -> bool: ...

    def session_close_utc(self, mic: str, d: date) -> datetime: ...

    def expected_session(self, mic: str, today: date) -> date: ...

    def sessions_in_range(self, mic: str, start: date, end: date) -> list[date]: ...


class WeekdaySessionCalendar:
    """Zero-dependency stdlib SessionCalendar using weekday rules and local venue close times."""

    def is_session(self, mic: str, d: date) -> bool:
        return d.weekday() < 5

    def session_close_utc(self, mic: str, d: date) -> datetime:
        tz_spec, close_t = VENUE_CLOSE_TIMES.get(mic.upper(), ("UTC", time(23, 59)))
        tz = ZoneInfo(tz_spec) if isinstance(tz_spec, str) else tz_spec
        local_dt = datetime.combine(d, close_t, tz)
        return local_dt.astimezone(ZoneInfo("UTC"))

    def expected_session(self, mic: str, today: date) -> date:
        cursor = today - timedelta(days=1)
        while cursor.weekday() >= 5:
            cursor -= timedelta(days=1)
        return cursor

    def sessions_in_range(self, mic: str, start: date, end: date) -> list[date]:
        out: list[date] = []
        cursor = start
        while cursor <= end:
            if cursor.weekday() < 5:
                out.append(cursor)
            cursor += timedelta(days=1)
        return out


_MIC_ALIASES: dict[str, str] = {
    "XNSE": "XBOM",
    "XTAF": "XTAI",
    "XHKF": "XHKG",
}

_DERIVATIVE_CLOSE_OVERRIDES: frozenset[str] = frozenset({"XTAF", "XHKF"})


def _register_athens() -> None:
    """Register Euronext Athens (XATH) when exchange_calendars does not ship it."""
    import exchange_calendars as _xcals
    from exchange_calendars import common_holidays as _ch
    from exchange_calendars.exchange_calendar import ExchangeCalendar as _EC
    from exchange_calendars.exchange_calendar import HolidayCalendar as _HC
    from pandas.tseries.holiday import EasterMonday as _EM
    from pandas.tseries.holiday import GoodFriday as _GF
    from pandas.tseries.holiday import Holiday as _H

    if "XATH" in _xcals.get_calendar_names():
        return
    rules = [
        _ch.new_years_day(),
        _H("Epiphany", month=1, day=6),
        _ch.orthodox_ash_monday(),
        _H("Greek Independence Day", month=3, day=25),
        _H("Catholic Good Friday (Euronext)", month=1, day=1, offset=_GF.offset, start_date="2026-01-01"),
        _H("Catholic Easter Monday (Euronext)", month=1, day=1, offset=_EM.offset, start_date="2026-01-01"),
        _ch.orthodox_good_friday(),
        _ch.orthodox_easter_monday(),
        _ch.european_labour_day(),
        _ch.orthodox_whit_monday(),
        _H("Assumption", month=8, day=15),
        _H("Ochi Day", month=10, day=28),
        _ch.christmas_eve(),
        _ch.christmas(),
        _ch.boxing_day(),
        _ch.new_years_eve(start_date="2027-01-01"),
    ]

    class XATHExchangeCalendar(_EC):
        """Euronext Athens: 10:00-17:20 Europe/Athens (https://athens.euronext.com)."""

        name = "XATH"
        tz = ZoneInfo("Europe/Athens")
        open_times = ((None, time(10)),)
        close_times = ((None, time(17, 20)),)

        @property
        def regular_holidays(self):
            return _HC(rules)

    _xcals.register_calendar_type("XATH", XATHExchangeCalendar)


class ExchangeCalendarsAdapter:
    """Holiday- and DST-exact SessionCalendar backed by optional `exchange-calendars`."""

    def __init__(self) -> None:
        self._cals: dict[str, Any] = {}
        self._fallback = WeekdaySessionCalendar()
        self._registered = False
        self._warned_bounds: set[tuple[str, str]] = set()

    def _get_cal(self, mic: str):
        import exchange_calendars as xcals

        if not self._registered:
            _register_athens()
            self._registered = True
        code = _MIC_ALIASES.get(mic.upper(), mic.upper())
        if code not in self._cals:
            try:
                self._cals[code] = xcals.get_calendar(code)
            except Exception:
                self._cals[code] = None
        return self._cals[code]

    @staticmethod
    def _cal_bounds(cal: Any) -> tuple[date, date]:
        return cal.first_session.date(), cal.last_session.date()

    def _warn_out_of_bounds(self, mic: str, boundary: str, d: date, first: date, last: date) -> None:
        key = (mic.upper(), boundary)
        if key not in self._warned_bounds:
            self._warned_bounds.add(key)
            log.warning(
                "Calendar %s date %s outside exchange_calendars bounds [%s, %s] (%s); "
                "falling back to WeekdaySessionCalendar",
                mic.upper(),
                d.isoformat(),
                first.isoformat(),
                last.isoformat(),
                boundary,
            )

    def is_session(self, mic: str, d: date) -> bool:
        import pandas as pd
        from exchange_calendars.errors import DateOutOfBounds

        cal = self._get_cal(mic)
        if cal is None:
            return self._fallback.is_session(mic, d)
        first, last = self._cal_bounds(cal)
        if d < first:
            self._warn_out_of_bounds(mic, "before_first", d, first, last)
            return self._fallback.is_session(mic, d)
        if d > last:
            self._warn_out_of_bounds(mic, "after_last", d, first, last)
            return self._fallback.is_session(mic, d)
        try:
            return bool(cal.is_session(pd.Timestamp(d)))
        except (DateOutOfBounds, KeyError):
            boundary = "before_first" if d < first else "after_last"
            self._warn_out_of_bounds(mic, boundary, d, first, last)
            return self._fallback.is_session(mic, d)

    def session_close_utc(self, mic: str, d: date) -> datetime:
        import pandas as pd
        from exchange_calendars.errors import DateOutOfBounds

        upper = mic.upper()
        if upper in _DERIVATIVE_CLOSE_OVERRIDES:
            return self._fallback.session_close_utc(upper, d)
        cal = self._get_cal(upper)
        if cal is None:
            return self._fallback.session_close_utc(upper, d)
        first, last = self._cal_bounds(cal)
        if d < first:
            self._warn_out_of_bounds(upper, "before_first", d, first, last)
            return self._fallback.session_close_utc(upper, d)
        if d > last:
            self._warn_out_of_bounds(upper, "after_last", d, first, last)
            return self._fallback.session_close_utc(upper, d)
        try:
            return cal.session_close(pd.Timestamp(d)).to_pydatetime()
        except (DateOutOfBounds, KeyError):
            boundary = "before_first" if d < first else "after_last"
            self._warn_out_of_bounds(upper, boundary, d, first, last)
            return self._fallback.session_close_utc(upper, d)

    def expected_session(self, mic: str, today: date) -> date:
        import pandas as pd
        from exchange_calendars.errors import DateOutOfBounds

        cal = self._get_cal(mic)
        if cal is None:
            return self._fallback.expected_session(mic, today)
        target = today - timedelta(days=1)
        first, last = self._cal_bounds(cal)
        if target < first:
            self._warn_out_of_bounds(mic, "before_first", target, first, last)
            return self._fallback.expected_session(mic, today)
        if target > last:
            self._warn_out_of_bounds(mic, "after_last", target, first, last)
            return self._fallback.expected_session(mic, today)
        try:
            prev = cal.date_to_session(pd.Timestamp(target), direction="previous")
            return prev.date()
        except (DateOutOfBounds, KeyError):
            boundary = "before_first" if target < first else "after_last"
            self._warn_out_of_bounds(mic, boundary, target, first, last)
            return self._fallback.expected_session(mic, today)

    def sessions_in_range(self, mic: str, start: date, end: date) -> list[date]:
        import pandas as pd
        from exchange_calendars.errors import DateOutOfBounds

        if start > end:
            return []
        cal = self._get_cal(mic)
        if cal is None:
            return self._fallback.sessions_in_range(mic, start, end)
        first, last = self._cal_bounds(cal)
        if end < first:
            self._warn_out_of_bounds(mic, "before_first", start, first, last)
            return self._fallback.sessions_in_range(mic, start, end)
        if start > last:
            self._warn_out_of_bounds(mic, "after_last", end, first, last)
            return self._fallback.sessions_in_range(mic, start, end)

        sessions: list[date] = []
        if start < first:
            self._warn_out_of_bounds(mic, "before_first", start, first, last)
            sessions.extend(self._fallback.sessions_in_range(mic, start, first - timedelta(days=1)))
        in_start = max(start, first)
        in_end = min(end, last)
        try:
            idx = cal.sessions_in_range(pd.Timestamp(in_start), pd.Timestamp(in_end))
            sessions.extend(ts.date() for ts in idx)
        except (DateOutOfBounds, KeyError):
            boundary = "before_first" if in_start < first else "after_last"
            self._warn_out_of_bounds(mic, boundary, in_end, first, last)
            sessions.extend(self._fallback.sessions_in_range(mic, in_start, in_end))
        if end > last:
            self._warn_out_of_bounds(mic, "after_last", end, first, last)
            sessions.extend(self._fallback.sessions_in_range(mic, last + timedelta(days=1), end))
        return sorted(set(sessions))


def default_calendar(*, prefer_exchange_calendars: bool = True) -> SessionCalendar:
    """Return ExchangeCalendarsAdapter if `[calendars]` is installed, else WeekdaySessionCalendar."""
    if prefer_exchange_calendars:
        try:
            import exchange_calendars  # noqa: F401

            return ExchangeCalendarsAdapter()
        except ImportError:
            pass
    return WeekdaySessionCalendar()
