"""Tests for v0.10.0 Alpha Vantage, Twelve Data Equity, ATHEX, and AIX sources."""

from __future__ import annotations

import json
from datetime import date

import pytest

from eod_market_data.cli import _builtin_source
from eod_market_data.models import (
    ProviderRateLimitError,
    ProviderSchemaError,
    ProviderUnavailableError,
    ValidationError,
)
from eod_market_data.sources import (
    AixSource,
    AlphaVantageSource,
    AthexSource,
    FetchTarget,
    FetchTask,
    RateLimiter,
    TwelveDataEquitySource,
)
from eod_market_data.sources.base import ALLOWED_EGRESS_HOSTS
from eod_market_data.symbology import resolve


def test_allowed_egress_hosts_include_aix() -> None:
    assert "data-feed.aix.kz" in ALLOWED_EGRESS_HOSTS


def test_twelvedata_equity_source_clips_window_and_redacts_key() -> None:
    seen: list[tuple[str, str | None]] = []

    def fake_get(url: str, *, timeout: float = 30.0, redact_secret: str | None = None) -> bytes:
        seen.append((url, redact_secret))
        return json.dumps(
            {
                "status": "ok",
                "values": [
                    {"datetime": "2026-09-10", "close": "999.0"},
                    {
                        "datetime": "2026-09-14",
                        "open": "120",
                        "high": "125",
                        "low": "119",
                        "close": "123.45",
                        "volume": "500",
                    },
                    {"datetime": "2026-09-15", "close": "999.0"},
                ],
            }
        ).encode()

    tok = "synthetic-td-fixture"
    src = TwelveDataEquitySource(api_key=tok, limiter=RateLimiter(100, 1.0), get_bytes=fake_get)
    task = FetchTask(
        source_name="twelvedata_equity",
        targets=(FetchTarget("XNAS:SYN:USD", "SYN", "XNAS", "USD"),),
        start_date=date(2026, 9, 11),
        end_date=date(2026, 9, 14),
    )
    batch = src.fetch(task)
    assert seen[0][1] == tok
    assert "end_date=2026-09-15" in seen[0][0]
    assert len(batch.bars) == 1
    assert batch.bars[0].trade_date == date(2026, 9, 14)
    assert batch.bars[0].close == 123.45
    assert batch.bars[0].volume == 500.0


def test_alphavantage_source_parses_daily_and_raises_on_quota() -> None:
    tok = "synthetic-av-fixture"

    def fake_get(url: str, *, timeout: float = 30.0, redact_secret: str | None = None) -> bytes:
        assert redact_secret == tok
        return json.dumps(
            {
                "Time Series (Daily)": {
                    "2026-09-14": {
                        "1. open": "10.0",
                        "2. high": "11.0",
                        "3. low": "9.5",
                        "4. close": "10.5",
                        "5. volume": "1000",
                    },
                    "2026-09-15": {"4. close": "99.0"},
                }
            }
        ).encode()

    src = AlphaVantageSource(api_key=tok, limiter=RateLimiter(100, 1.0), get_bytes=fake_get)
    task = FetchTask(
        source_name="alphavantage",
        targets=(FetchTarget("XLON:SYN:GBP", "SYN.LON", "XLON", "GBP"),),
        start_date=date(2026, 9, 10),
        end_date=date(2026, 9, 14),
    )
    batch = src.fetch(task)
    assert len(batch.bars) == 1
    assert batch.bars[0].close == 10.5
    assert batch.bars[0].volume == 1000.0

    src_quota = AlphaVantageSource(
        api_key=tok,
        limiter=RateLimiter(100, 1.0),
        get_bytes=lambda *a, **kw: json.dumps({"Information": "daily rate limit reached"}).encode(),
    )
    with pytest.raises(ProviderRateLimitError):
        src_quota.fetch(task)

    with pytest.raises(ProviderUnavailableError):
        AlphaVantageSource(api_key="", get_bytes=fake_get).fetch(task)


def test_athex_source_uses_last_tick_of_day() -> None:
    payload = [
        ["2026-09-14T10:30:00+03:00", 9.50],
        ["2026-09-14T17:15:00+03:00", 9.70],
        ["2026-09-15T10:30:00+03:00", 9.99],
    ]
    src = AthexSource(get_bytes=lambda *a, **kw: json.dumps(payload).encode())
    task = FetchTask(
        source_name="athex",
        targets=(FetchTarget("XATH:SYN:EUR", "SYN", "XATH", "EUR"),),
        start_date=date(2026, 9, 14),
        end_date=date(2026, 9, 14),
    )
    batch = src.fetch(task)
    assert len(batch.bars) == 1
    assert batch.bars[0].close == 9.70
    assert batch.bars[0].volume is None

    bad_task = FetchTask(
        "athex", (FetchTarget("XATH:BAD:EUR", "../bad", "XATH", "EUR"),), date(2026, 9, 14), date(2026, 9, 14)
    )
    with pytest.raises(ValidationError):
        src.fetch(bad_task)


def test_aix_source_parses_closing_price_and_volume() -> None:
    payload = [
        {
            "date": "2026-09-14T00:00:00Z",
            "open": 10.0,
            "high": 10.5,
            "low": 9.8,
            "close": 10.1,
            "closingPrice": 10.25,
            "volume": 420,
        },
        {"date": "2026-09-13T00:00:00Z", "closingPrice": None, "volume": 0},
        {"date": "2026-09-15T00:00:00Z", "closingPrice": 99.0, "volume": 1},
    ]
    src = AixSource(get_bytes=lambda *a, **kw: json.dumps(payload).encode())
    task = FetchTask(
        source_name="aix",
        targets=(FetchTarget("AIXK:SYN:USD", "SYN", "AIXK", "USD"),),
        start_date=date(2026, 9, 10),
        end_date=date(2026, 9, 14),
    )
    batch = src.fetch(task)
    assert len(batch.bars) == 1
    assert batch.bars[0].close == 10.25
    assert batch.bars[0].volume == 420.0

    bad_src = AixSource(get_bytes=lambda *a, **kw: b'{"not": "a list"}')
    with pytest.raises(ProviderSchemaError):
        bad_src.fetch(task)


def test_cli_and_symbology_wire_v010_sources() -> None:
    assert isinstance(_builtin_source("alphavantage", None), AlphaVantageSource)
    assert isinstance(_builtin_source("twelvedata_equity", None), TwelveDataEquitySource)
    assert isinstance(_builtin_source("athex", None), AthexSource)
    assert isinstance(_builtin_source("aix", None), AixSource)

    def _fake_post(url, payload):
        return [
            {
                "data": [
                    {
                        "exchCode": "GA",
                        "ticker": "SYNG",
                        "name": "Synthetic Athens Bank",
                        "securityType": "Common Stock",
                    },
                    {"exchCode": "KX", "ticker": "SYNK", "name": "Synthetic Astana Co", "securityType": "Common Stock"},
                ]
            }
        ]

    cands = resolve("GR0000000001", get_bytes=lambda *a, **kw: b"[]", post_json=_fake_post)
    by_mic = {c.mic: c for c in cands}
    assert by_mic["XATH"].fetchable_by == ("athex",)
    assert by_mic["AIXK"].fetchable_by == ("aix",)
