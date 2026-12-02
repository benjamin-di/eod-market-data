"""SessionCalendar protocol: stdlib weekday+close-time core and lazy [calendars] adapter."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone, tzinfo
from typing import Protocol, runtime_checkable
from zoneinfo import ZoneInfo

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


class ExchangeCalendarsAdapter:
    """Holiday- and DST-exact SessionCalendar backed by optional `exchange-calendars`."""

    def __init__(self) -> None:
        self._cals: dict[str, object] = {}
        self._fallback = WeekdaySessionCalendar()
        self._registered = False

    def _get_cal(self, mic: str):
        import exchange_calendars as xcals

        if not self._registered:
            from . import calendar as legacy_cal

            legacy_cal._register_athens()
            self._registered = True
        code = _MIC_ALIASES.get(mic.upper(), mic.upper())
        if code not in self._cals:
            try:
                self._cals[code] = xcals.get_calendar(code)
            except Exception:
                self._cals[code] = None
        return self._cals[code]

    def is_session(self, mic: str, d: date) -> bool:
        import pandas as pd

        cal = self._get_cal(mic)
        if cal is None:
            return self._fallback.is_session(mic, d)
        return bool(cal.is_session(pd.Timestamp(d)))

    def session_close_utc(self, mic: str, d: date) -> datetime:
        import pandas as pd

        upper = mic.upper()
        if upper in _DERIVATIVE_CLOSE_OVERRIDES:
            return self._fallback.session_close_utc(upper, d)
        cal = self._get_cal(upper)
        if cal is None:
            return self._fallback.session_close_utc(upper, d)
        return cal.session_close(pd.Timestamp(d)).to_pydatetime()

    def expected_session(self, mic: str, today: date) -> date:
        import pandas as pd

        cal = self._get_cal(mic)
        if cal is None:
            return self._fallback.expected_session(mic, today)
        prev = cal.date_to_session(pd.Timestamp(today - timedelta(days=1)), direction="previous")
        return prev.date()

    def sessions_in_range(self, mic: str, start: date, end: date) -> list[date]:
        import pandas as pd

        cal = self._get_cal(mic)
        if cal is None:
            return self._fallback.sessions_in_range(mic, start, end)
        idx = cal.sessions_in_range(pd.Timestamp(start), pd.Timestamp(end))
        return [ts.date() for ts in idx]


def default_calendar(*, prefer_exchange_calendars: bool = True) -> SessionCalendar:
    """Return ExchangeCalendarsAdapter if `[calendars]` is installed, else WeekdaySessionCalendar."""
    if prefer_exchange_calendars:
        try:
            import exchange_calendars  # noqa: F401

            return ExchangeCalendarsAdapter()
        except ImportError:
            pass
    return WeekdaySessionCalendar()
