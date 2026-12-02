"""Official HKEX Daily Quotations bulk (`venue_date`) source (stdlib only, unadjusted)."""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from html import unescape

from ..calendars import SessionCalendar, WeekdaySessionCalendar
from ..models import Bar, Batch, ProviderSchemaError
from .base import FetchTarget, FetchTask, http_get_bytes, sha256_bytes


def _hk_num(raw: str, *, allow_zero: bool = False) -> float:
    if not re.fullmatch(r"\d+(?:,\d{3})*(?:\.\d+)?", raw):
        raise ProviderSchemaError(f"Invalid HKEX number: {raw!r}")
    val = float(raw.replace(",", ""))
    if not math.isfinite(val) or (val < 0 if allow_zero else val <= 0):
        raise ProviderSchemaError(f"Invalid HKEX number: {raw!r}")
    return val


def parse_hkex_dayquot(
    text: str,
    targets: Sequence[FetchTarget],
    session: date,
    *,
    calendar: SessionCalendar | None = None,
    now: datetime | None = None,
    payload_sha256: str = "",
) -> Batch:
    """Parse one HKEX Daily Quotations HTML file into Bars for all requested HKEX targets."""
    cal = calendar or WeekdaySessionCalendar()
    now_utc = now or datetime.now(UTC)
    if not cal.is_session("XHKG", session) or now_utc < cal.session_close_utc("XHKG", session) + timedelta(minutes=15):
        raise ProviderSchemaError("HKEX session not yet completed")

    section = re.search(r'<a\s+name\s*=\s*"quotations"\s*>QUOTATIONS</a>(.*?)<a\s+name\s*=\s*"sales_all"', text, re.S)
    stamp = re.search(r"DATE:\s*(\d{2} [A-Z]{3} \d{4})\s*\(", text)
    if (
        not stamp
        or datetime.strptime(stamp[1], "%d %b %Y").date() != session
        or "THE STOCK EXCHANGE OF HONG KONG LIMITED" not in text
        or not section
    ):
        raise ProviderSchemaError("HKEX report identity, date, or section mismatch")

    lines = unescape(re.sub(r"<[^>]+>", "", section[1])).splitlines()
    heading = " ".join(" ".join(lines[:6]).split())
    if "CUR PRV.CLO./ ASK/ HIGH/ SHARES TRADED/ CLOSING BID LOW TURNOVER ($)" not in heading:
        raise ProviderSchemaError("HKEX quotation column schema changed")

    parsed_rows: dict[int, list[tuple[int, re.Match[str]]]] = {}
    for i, line in enumerate(lines):
        m = re.fullmatch(r"\s*\*?\s*(\d+)\s+(.+?)\s+(HKD|USD|RMB|CNY)\s+(.+?)\s*", line)
        if m:
            parsed_rows.setdefault(int(m[1]), []).append((i, m))

    bars: list[Bar] = []
    for tgt in targets:
        code = int(tgt.symbol)
        matches = parsed_rows.get(code, [])
        if len(matches) != 1:
            raise ProviderSchemaError(f"HKEX missing or duplicate stock code {code}")
        i, match = matches[0]
        expected_name = tgt.config.get("hkex_name")
        if expected_name and match[2].strip() != expected_name:
            raise ProviderSchemaError(f"HKEX stock name mismatch for {code}: {match[2].strip()!r}")
        if tgt.currency and match[3] != tgt.currency.upper():
            raise ProviderSchemaError(f"HKEX currency mismatch for {code}: {match[3]!r}")
        first = match[4].split()
        second = lines[i + 1].split() if i + 1 < len(lines) else []
        if len(first) != 4 or len(second) != 4 or not lines[i + 1].startswith(" " * 20):
            raise ProviderSchemaError(f"HKEX suspended or malformed two-line quotation for {code}")
        close = _hk_num(second[0])
        volume = _hk_num(first[3], allow_zero=True)
        high = _hk_num(first[2])
        low = _hk_num(second[2])
        if volume != int(volume):
            raise ProviderSchemaError(f"Non-integer HKEX volume for {code}")
        if not (low <= close <= high):
            raise ProviderSchemaError(f"HKEX close {close} outside [{low}, {high}] for {code}")
        bars.append(
            Bar(
                instrument_id=tgt.instrument_id,
                trade_date=session,
                provider="hkex",
                open=None,
                high=high,
                low=low,
                close=close,
                volume=volume,
                basis="unadjusted",
            )
        )
    return Batch(source="hkex", bars=tuple(bars), payload_sha256=payload_sha256)


class HkexSource:
    """Official HKEX Daily Quotations bulk PullSource (`granularity = 'venue_date'`)."""

    name = "hkex"
    basis = "unadjusted"
    granularity = "venue_date"

    def __init__(self, *, calendar: SessionCalendar | None = None, get_bytes=http_get_bytes) -> None:
        self.calendar = calendar or WeekdaySessionCalendar()
        self._get_bytes = get_bytes

    def fetch(self, task: FetchTask) -> Batch:
        session = task.start_date
        url = f"https://www.hkex.com.hk/eng/stat/smstat/dayquot/d{session:%y%m%d}e.htm"
        raw = self._get_bytes(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "text/html"}, timeout=30.0)
        return parse_hkex_dayquot(
            raw.decode("latin-1"),
            task.targets,
            session,
            calendar=self.calendar,
            payload_sha256=sha256_bytes(raw),
        )
