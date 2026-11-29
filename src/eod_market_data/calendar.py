"""Holiday- and DST-aware multi-venue exchange calendar helpers."""

from __future__ import annotations

import datetime as _dt
import os
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

import exchange_calendars as _xcals
import pandas as _pd
from pandas.tseries.holiday import EasterMonday, GoodFriday

_CALS: dict[str, _xcals.ExchangeCalendar] = {}


def _cal(code: str) -> _xcals.ExchangeCalendar:
    if code not in _CALS:
        _CALS[code] = _xcals.get_calendar(code)
    return _CALS[code]


def _register_athens() -> None:
    """Register Euronext Athens (XATH) when exchange_calendars does not ship it."""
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


_register_athens()

_YF_SUFFIX_TO_CAL = {
    "MI": "XMIL",
    "PA": "XPAR",
    "PAR": "XPAR",
    "L": "XLON",
    "LON": "XLON",
    "DE": "XETR",
    "DEX": "XETR",
    "AX": "XASX",
    "LS": "XLIS",
    "HK": "XHKG",
    "KS": "XKRX",
    "VI": "XWBO",
    "AT": "XATH",
    "SW": "XSWX",
    "AS": "XAMS",
    "ST": "XSTO",
    "T": "XTKS",
    "TO": "XTSE",
    "SI": "XSES",
}


def calendar_of(source: object, ticker: object) -> str | None:
    """Return the exchange_calendars code for a security row, or None if unmapped."""
    tkr = str(ticker) if ticker is not None else ""
    if tkr in ("", "nan", "None"):
        tkr = ""
    tkr = tkr.strip()
    if tkr:
        if "." not in tkr:
            return "XNYS"
        suffix = tkr.rsplit(".", 1)[-1]
        return _YF_SUFFIX_TO_CAL.get(suffix)
    src = str(source).lower() if source is not None else ""
    if "frankfurt" in src or "xfra" in src:
        return "XFRA"
    if "aix" in src:
        return "AIXK"
    return None


def is_session_for(cal_code: str, d: _dt.date) -> bool:
    """Return True if `d` is a trading session on `cal_code`."""
    return bool(_cal(cal_code).is_session(_pd.Timestamp(d)))


def session_close_for(cal_code: str, d: _dt.date) -> _dt.datetime:
    """UTC scheduled close, including local DST and half-days."""
    return _cal(cal_code).session_close(_pd.Timestamp(d)).to_pydatetime()


def reporting_day(now: _dt.datetime | None = None, *, env_var: str = "PORTFOLIO_THROUGH_DATE") -> _dt.date:
    """Return the coordinator-captured cutoff date if set, else `completed_reporting_day(now)`."""
    value = os.environ.get(env_var)
    return _dt.date.fromisoformat(value) if value else completed_reporting_day(now)


def expected_session_for(cal_code: str, today: _dt.date | None = None) -> _dt.date:
    """Latest `cal_code` session strictly before `today` (UTC date). Holiday/weekend-aware."""
    if today is None:
        today = _dt.datetime.now(_dt.UTC).date()
    prev = _cal(cal_code).date_to_session(_pd.Timestamp(today - _dt.timedelta(days=1)), direction="previous")
    return prev.date()


def expected_session_for_listing(source: object, ticker: object, today: _dt.date | None = None) -> _dt.date:
    """Venue session, or previous weekday estimate for unmapped non-US venues."""
    today = today or _dt.datetime.now(_dt.UTC).date()
    cal = calendar_of(source, ticker)
    if cal:
        return expected_session_for(cal, today)
    previous = today - _dt.timedelta(days=1)
    while previous.weekday() >= 5:
        previous -= _dt.timedelta(days=1)
    return previous


def expected_session(today: _dt.date | None = None) -> _dt.date:
    return expected_session_for("XNYS", today)


def is_session(d: _dt.date) -> bool:
    return is_session_for("XNYS", d)


def completed_reporting_day(now: _dt.datetime | None = None) -> _dt.date:
    """Completed global reporting weekday (17:00 America/New_York cutoff, skipping weekends)."""
    local = (now or _dt.datetime.now(_dt.UTC)).astimezone(ZoneInfo("America/New_York"))
    day = local.date() - _dt.timedelta(days=int(local.hour < 17))
    while day.weekday() >= 5:
        day -= _dt.timedelta(days=1)
    return day


@lru_cache(maxsize=16)
def stoxx_holidays(year: int) -> set[date]:
    """STOXX index dissemination holidays (https://www.stoxx.com/res-dissemination)."""
    holidays = {date(y, m, d) for y in (year - 1, year, year + 1) for m, d in ((1, 1), (12, 25), (12, 26))}
    for holiday in (GoodFriday, EasterMonday):
        holidays.update(holiday.dates(str(year - 1), str(year + 1)).date)
    return holidays


def stoxx_session(d: date) -> date:
    holidays = stoxx_holidays(d.year)
    while d.weekday() >= 5 or d in holidays:
        d -= timedelta(days=1)
    return d


def stoxx_complete(d: date, now: datetime) -> bool:
    cutoff = datetime.combine(d, time(20, 30), ZoneInfo("Europe/Berlin"))
    return stoxx_session(d) == d and now >= cutoff
