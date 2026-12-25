"""Tests for v0.9.0 Börse Frankfurt / Xetra (XFRA, XETR) MDS history and REST bond master-data source."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime
from typing import Any

import pytest

from eod_market_data.cli import _builtin_source
from eod_market_data.models import ProviderSchemaError, ProviderUnavailableError, ValidationError
from eod_market_data.sources import (
    BF_API_BASE,
    BF_HOME,
    BF_TOKEN_URL,
    BF_WS_URL,
    BoerseFrankfurtSource,
    FetchTarget,
    FetchTask,
    parse_boerse_frankfurt_snapshot,
)
from eod_market_data.sources.base import ALLOWED_EGRESS_HOSTS
from eod_market_data.symbology import resolve


class _FakeSocket:
    def __init__(
        self,
        bars: list[dict[str, Any]] = (),  # type: ignore[assignment]
        *,
        error: str | None = None,
        complete: bool = True,
        auth_error: bool = False,
        ttl: int = 300,
    ) -> None:
        self.bars = list(bars)
        self.error = error
        self.complete = complete
        self.auth_error = auth_error
        self.ttl = ttl
        self.sent: list[dict[str, Any]] = []
        self.messages: list[dict[str, Any]] = []

    def __enter__(self) -> _FakeSocket:
        return self

    def __exit__(self, *args: Any) -> None:
        return None

    def send(self, payload: str) -> None:
        req = json.loads(payload)
        self.sent.append(req)
        rid = req["requestId"]
        if "subscribeAuthentication" in req:
            if self.auth_error:
                self.messages.append(
                    {"requestId": rid, "isError": True, "errorMessage": "rejected synthetic-guest-token"}
                )
            else:
                self.messages.append({"requestId": rid, "dataAuthentication": {"secondsToLive": self.ttl}})
        elif "listTimeseries" in req:
            self.messages.append({"requestId": "unrelated", "isComplete": True})
            self.messages.extend({"requestId": rid, "dataTimeseries": bar} for bar in self.bars)
            if self.error:
                self.messages.append({"requestId": rid, "isError": True, "errorMessage": self.error})
            elif self.complete:
                self.messages.append({"requestId": rid, "isComplete": True})

    def recv(self, timeout: float = 10.0) -> str:
        if not self.messages:
            raise TimeoutError("snapshot did not complete")
        return json.dumps(self.messages.pop(0))


def _make_fake_get(seen_headers: list[tuple[str, dict[str, str]]] | None = None):
    def _get(url: str, *, headers: dict[str, str] | None = None, timeout: float = 30.0, retries: int = 0) -> bytes:
        hdrs = dict(headers or {})
        if seen_headers is not None:
            seen_headers.append((url, hdrs))
        if url == BF_HOME:
            return b'<script src="main.fixture123.js"></script>'
        if url.endswith("main.fixture123.js"):
            return b'tracing:{salt:"public-fixture"},mds:{tracingId:"public-trace-fixture"}'
        if url == BF_TOKEN_URL:
            return b'{"token":"synthetic-guest-token"}'
        if url.startswith(f"{BF_API_BASE}/master_data_bond?"):
            return b'{"isin":"XS0000000001","coupon":5.25,"currency":"EUR"}'
        raise AssertionError(f"Unexpected URL: {url}")

    return _get


def test_allowed_egress_hosts_include_deutsche_boerse() -> None:
    assert "api.live.deutsche-boerse.com" in ALLOWED_EGRESS_HOSTS
    assert "live.deutsche-boerse.com" in ALLOWED_EGRESS_HOSTS


def test_build_headers_signs_rest_and_mds_token() -> None:
    src = BoerseFrankfurtSource(get_bytes=_make_fake_get())
    fixed = datetime(2026, 11, 11, 14, 30, 5, 123000, tzinfo=UTC)
    rest_url = f"{BF_API_BASE}/master_data_bond?isin=XS0000000001"
    h_rest = src.build_headers(rest_url, now=fixed)
    assert h_rest["client-date"] == "2026-11-11T14:30:05Z"
    assert (
        h_rest["x-client-traceid"]
        == hashlib.md5(("2026-11-11T14:30:05Z" + rest_url + "public-fixture").encode()).hexdigest()
    )
    assert h_rest["x-security"] == hashlib.md5(b"202611111430").hexdigest()
    assert "X-Request-Trace-ID" not in h_rest

    h_tok = src.build_headers(BF_TOKEN_URL, now=fixed)
    assert h_tok["X-Request-Datetime"] == "2026-11-11T14:30:05.123Z"
    assert (
        h_tok["X-Request-Trace-ID"]
        == hashlib.sha256(b"/mdstokenservice/token@2026-11-11T14:30:05.123ZWpublic-trace-fixture").hexdigest()
    )


def test_fetch_xetr_equity_and_xfra_bond() -> None:
    ws_calls: list[tuple[str, dict[str, Any]]] = []

    def _connect(url: str, **kwargs: Any) -> _FakeSocket:
        ws_calls.append((url, kwargs))
        return sock

    # 1. XETR equity -> Bar
    sock = _FakeSocket(
        [
            {"date": "2026-11-11", "open": 99.0, "high": 102.0, "low": 98.5, "close": 101.25, "quantity": 7},
            {"date": "2026-11-03", "close": 100.0, "quantity": None},
            {"date": "2026-11-02", "close": 999.0},
            {"date": "bad", "close": 999.0},
            {"date": "2026-11-04", "close": "nan"},
        ]
    )
    src = BoerseFrankfurtSource(get_bytes=_make_fake_get(), ws_connect=_connect)
    task = FetchTask(
        source_name="boerse_frankfurt",
        targets=(
            FetchTarget(
                instrument_id="XETR:DE0000000001:EUR",
                symbol="DE0000000001",
                mic="XETR",
                currency="EUR",
                config={"isin": "DE0000000001", "mic": "XETR", "price_unit": "currency"},
            ),
        ),
        start_date=date(2026, 11, 3),
        end_date=date(2026, 11, 11),
    )
    batch = src.fetch(task)
    assert ws_calls[-1][0] == BF_WS_URL
    assert sock.sent[1]["listTimeseries"]["marketstateId"] == "DELAYED[DE0000000001@ETR]"
    assert sock.sent[1]["listTimeseries"]["quality"] == "DELAYED"
    assert len(batch.bars) == 2
    assert batch.points == ()
    assert batch.bars[0].trade_date == date(2026, 11, 3)
    assert batch.bars[0].close == 100.0
    assert batch.bars[0].open is None
    assert batch.bars[0].high is None
    assert batch.bars[0].low is None
    assert batch.bars[0].volume is None
    assert batch.bars[1].trade_date == date(2026, 11, 11)
    assert batch.bars[1].close == 101.25
    assert batch.bars[1].volume == 7.0

    # 2. XFRA bond -> Point(field="clean_price_pct")
    sock = _FakeSocket([{"date": "2026-11-11", "close": 95.4, "quantity": 10000}])
    bond_task = FetchTask(
        source_name="boerse_frankfurt",
        targets=(
            FetchTarget(
                instrument_id="XFRA:XS0000000001:EUR",
                symbol="XS0000000001",
                mic="XFRA",
                currency="EUR",
                config={"isin": "XS0000000001", "mic": "XFRA", "kind": "bond"},
            ),
        ),
        start_date=date(2026, 11, 3),
        end_date=date(2026, 11, 11),
    )
    bond_batch = src.fetch(bond_task)
    assert sock.sent[1]["listTimeseries"]["marketstateId"] == "XS0000000001@FRA"
    assert "quality" not in sock.sent[1]["listTimeseries"]
    assert bond_batch.bars == ()
    assert len(bond_batch.points) == 1
    assert bond_batch.points[0].field == "clean_price_pct"
    assert bond_batch.points[0].value == 95.4


def test_master_data_bond_and_endpoint_validation() -> None:
    src = BoerseFrankfurtSource(get_bytes=_make_fake_get())
    data = src.fetch_data("master_data_bond", {"isin": "XS0000000001"})
    assert data["isin"] == "XS0000000001"
    assert data["coupon"] == 5.25
    with pytest.raises(ValueError, match="Unsupported Frankfurt data endpoint"):
        src.fetch_data("unapproved", {})


def test_mds_errors_never_leak_guest_token() -> None:
    for opts in ({"error": "rejected synthetic-guest-token"}, {"auth_error": True}, {"ttl": 10}):
        sock = _FakeSocket([{"date": "2026-11-11", "close": 100.0}], **opts)
        src = BoerseFrankfurtSource(get_bytes=_make_fake_get(), ws_connect=lambda *a, _s=sock, **kw: _s)
        with pytest.raises(ProviderUnavailableError) as exc_info:
            src.fetch_data(
                "price_history",
                {"isin": "XS0000000001", "mic": "XFRA", "minDate": "2026-11-03", "maxDate": "2026-11-11"},
            )
        assert "synthetic-guest-token" not in str(exc_info.value)

    incomplete = _FakeSocket([{"date": "2026-11-11", "close": 100.0}], complete=False)
    src_inc = BoerseFrankfurtSource(get_bytes=_make_fake_get(), ws_connect=lambda *a, **kw: incomplete)
    with pytest.raises(TimeoutError):
        src_inc.fetch_data(
            "price_history",
            {"isin": "XS0000000001", "mic": "XFRA", "minDate": "2026-11-03", "maxDate": "2026-11-11"},
        )


def test_parse_and_validation_errors() -> None:
    with pytest.raises(ValidationError):
        parse_boerse_frankfurt_snapshot(
            [], "XETR:TEST:EUR", start=date(2026, 11, 1), end=date(2026, 11, 5), price_unit="bad"
        )

    src = BoerseFrankfurtSource(get_bytes=lambda *a, **kw: b"<html>no bundle</html>")
    with pytest.raises(ProviderSchemaError, match="main JS bundle"):
        src.build_headers(BF_TOKEN_URL)


def test_symbology_and_cli_wire_boerse_frankfurt() -> None:
    src = _builtin_source("boerse_frankfurt", None)
    assert isinstance(src, BoerseFrankfurtSource)

    def _fake_post(url: str, payload: Any) -> Any:
        return [
            {
                "data": [
                    {
                        "exchCode": "GY",
                        "ticker": "SYN1",
                        "name": "Synthetic Xetra ETF",
                        "securityType": "ETP",
                    },
                    {
                        "exchCode": "GF",
                        "ticker": "SYNB",
                        "name": "Synthetic Frankfurt Bond",
                        "securityType": "Corporate Bond",
                    },
                ]
            }
        ]

    cands = resolve("DE0000000001", get_bytes=lambda *a, **kw: b'{"aaData":[]}', post_json=_fake_post)
    by_mic = {c.mic: c for c in cands}
    assert "XETR" in by_mic
    assert by_mic["XETR"].fetchable_by == ("boerse_frankfurt",)
    assert by_mic["XETR"].kind == "etf"
    assert by_mic["XETR"].price_unit == "currency"
    assert "XFRA" in by_mic
    assert by_mic["XFRA"].fetchable_by == ("boerse_frankfurt",)
    assert by_mic["XFRA"].kind == "bond"
    assert by_mic["XFRA"].price_unit == "pct_of_par"
