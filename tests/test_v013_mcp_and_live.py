"""Tests for v0.13.0 Slice 2: unified MCP tool registration, live-lookup resilience, Frankfurt parser hygiene, and symbology executor/headers."""

from __future__ import annotations

import asyncio
import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from fastmcp import FastMCP

import eod_market_data.mcp_app as mcp_app_mod
import eod_market_data.symbology as symbology_mod
from eod_market_data import (
    Bar,
    Batch,
    Instrument,
    MarketDB,
    ProviderNoDataError,
    ProviderRateLimitError,
    ProviderSchemaError,
    ProviderUnavailableError,
    QueryService,
    ReadStore,
)
from eod_market_data.mcp_app import _live_fetch_candidate, _LiveFetchCache, create_mcp_server
from eod_market_data.mcp_server import register
from eod_market_data.sources.base import FetchTask, http_budget
from eod_market_data.sources.boerse_frankfurt import (
    BF_HOME,
    BF_TOKEN_URL,
    BoerseFrankfurtSource,
    parse_boerse_frankfurt_snapshot,
)
from eod_market_data.symbology import Candidate, _search_nasdaq, resolve

SHARED_TOOLS = (
    "eod_inspect",
    "eod_search",
    "eod_get",
    "eod_list_instruments",
    "eod_get_series",
    "eod_get_latest",
    "eod_get_latest_batch",
    "eod_get_points",
    "eod_get_fx_rate",
    "eod_get_fx_rates",
    "eod_get_yield_curve",
)


def _seed_synthetic_db(tmp_path: Path) -> QueryService:
    db_path = tmp_path / "synthetic.db"
    db = MarketDB(db_path)
    inst = Instrument(
        instrument_id="XNAS:SYNA:USD",
        kind="equity",
        price_unit="currency",
        currency="USD",
        mic="XNAS",
        name="Synthetic Alpha Corp",
    )
    bars = (
        Bar("XNAS:SYNA:USD", date(2026, 6, 1), "nasdaq", 100.0, "split_adjusted", 99.0, 101.0, 98.5, 500.0),
        Bar("XNAS:SYNA:USD", date(2026, 6, 2), "nasdaq", 105.0, "split_adjusted", 101.0, 106.0, 100.5, 600.0),
    )
    db.ingest(Batch(source="seed", instruments=(inst,), bars=bars))
    return QueryService(ReadStore.open(db_path))


# ---------------------------------------------------------------------------
# 1. Unified FastMCP registration & schema parity
# ---------------------------------------------------------------------------


def test_fastmcp_sync_and_async_schema_parity_and_status_gating(tmp_path: Path) -> None:
    qs = _seed_synthetic_db(tmp_path)

    async def _check() -> None:
        m_sync = FastMCP(name="sync-test")
        sync_names = register(m_sync, qs)
        assert len(sync_names) == 11
        assert "eod_status" not in sync_names

        m_sync_with_status = FastMCP(name="sync-status-test")
        sync_status_names = register(
            m_sync_with_status,
            qs,
            sync_status_fn=lambda: {"status": "ok", "overdue_sources": []},
        )
        assert len(sync_status_names) == 12
        assert "eod_status" in sync_status_names

        m_async = create_mcp_server(qs, allow_live_fetch=False)
        async_tools = await m_async.list_tools()
        assert len(async_tools) == 12

        for name in SHARED_TOOLS:
            t_sync = await m_sync.get_tool(name)
            t_async = await m_async.get_tool(name)
            assert t_sync is not None, f"missing sync tool {name}"
            assert t_async is not None, f"missing async tool {name}"
            assert t_sync.parameters == t_async.parameters, f"schema mismatch for {name}"
            assert t_sync.description == t_async.description, f"description mismatch for {name}"

        # eod_get_latest exposes `on` and passes it through on both sync and async servers
        latest_tool = await m_sync.get_tool("eod_get_latest")
        assert "on" in latest_tool.parameters["properties"]

        sync_res = await m_sync.call_tool("eod_get_latest", {"instrument_id": "XNAS:SYNA:USD", "on": "2026-06-01"})
        async_res = await m_async.call_tool("eod_get_latest", {"instrument_id": "XNAS:SYNA:USD", "on": "2026-06-01"})
        sync_payload = json.loads(sync_res.content[0].text)
        async_payload = json.loads(async_res.content[0].text)
        assert sync_payload["ok"] is True
        assert sync_payload["data"]["bar"]["date"] == "2026-06-01"
        assert sync_payload["data"]["bar"]["close"] == 100.0
        assert async_payload == sync_payload

    asyncio.run(_check())


# ---------------------------------------------------------------------------
# 2. Live-lookup venue_date retry resilience
# ---------------------------------------------------------------------------


def test_live_fetch_candidate_retries_prior_venue_date_tasks(monkeypatch: pytest.MonkeyPatch) -> None:
    cand = Candidate(
        instrument_id="XNSE:SYNT:INR",
        name="Synthetic Venue Corp",
        kind="equity",
        currency="INR",
        mic="XNSE",
        ticker="SYNT",
        fetchable_by=("nse_cm",),
        sources={"nse_cm": {"symbol": "SYNT"}},
    )

    attempted: list[date] = []
    outcomes: dict[date, str | Bar] = {}

    class _FakeVenueDateSource:
        name = "nse_cm"
        basis = "unadjusted"
        granularity = "venue_date"

        def fetch(self, task: FetchTask) -> Batch:
            d = task.start_date
            attempted.append(d)
            outcome = outcomes.get(d, "nodata")
            if outcome == "nodata":
                raise ProviderNoDataError(f"no data on {d}")
            if outcome == "empty":
                return Batch(source=self.name, bars=())
            assert isinstance(outcome, Bar)
            return Batch(source=self.name, bars=(outcome,))

    dates = [date(2026, 6, 1), date(2026, 6, 2), date(2026, 6, 3), date(2026, 6, 4)]

    def _fake_plan_tasks(src: Any, targets: Any, **_kw: Any) -> list[FetchTask]:
        return [FetchTask(source_name=src.name, targets=tuple(targets), start_date=d, end_date=d) for d in dates]

    monkeypatch.setattr(mcp_app_mod, "_builtin_source", lambda name, _cal: _FakeVenueDateSource())
    monkeypatch.setattr(mcp_app_mod, "plan_tasks", _fake_plan_tasks)

    # Case A: tasks[-1] raises ProviderNoDataError, tasks[-2] succeeds
    attempted.clear()
    outcomes.clear()
    outcomes[date(2026, 6, 4)] = "nodata"
    outcomes[date(2026, 6, 3)] = Bar("XNSE:SYNT:INR", date(2026, 6, 3), "nse_cm", 250.0, "unadjusted")
    res_a = _live_fetch_candidate(cand, "synt", cache=_LiveFetchCache())
    assert res_a is not None
    assert res_a["status"] == "ok"
    assert res_a["bar"]["date"] == "2026-06-03"
    assert res_a["bar"]["close"] == 250.0
    assert attempted == [date(2026, 6, 4), date(2026, 6, 3)]

    # Case B: tasks[-1] returns empty batch, tasks[-2] raises ProviderNoDataError, tasks[-3] succeeds
    attempted.clear()
    outcomes.clear()
    outcomes[date(2026, 6, 4)] = "empty"
    outcomes[date(2026, 6, 3)] = "nodata"
    outcomes[date(2026, 6, 2)] = Bar("XNSE:SYNT:INR", date(2026, 6, 2), "nse_cm", 245.0, "unadjusted")
    res_b = _live_fetch_candidate(cand, "synt", cache=_LiveFetchCache())
    assert res_b is not None
    assert res_b["bar"]["date"] == "2026-06-02"
    assert attempted == [date(2026, 6, 4), date(2026, 6, 3), date(2026, 6, 2)]

    # Case C: all 3 newest tasks fail -> capped at 3 attempts, does not touch tasks[-4]
    attempted.clear()
    outcomes.clear()
    outcomes[date(2026, 6, 1)] = Bar("XNSE:SYNT:INR", date(2026, 6, 1), "nse_cm", 240.0, "unadjusted")
    res_c = _live_fetch_candidate(cand, "synt", cache=_LiveFetchCache())
    assert res_c is None
    assert attempted == [date(2026, 6, 4), date(2026, 6, 3), date(2026, 6, 2)]


# ---------------------------------------------------------------------------
# 3. BoerseFrankfurtSource WS budget clamping & parser hygiene
# ---------------------------------------------------------------------------


def test_boerse_frankfurt_ws_clamps_to_http_budget() -> None:
    ws_open_kwargs: dict[str, Any] = {}
    recv_timeouts: list[float] = []

    class _BudgetSocket:
        def __init__(self) -> None:
            self._msgs: list[dict[str, Any]] = []

        def __enter__(self) -> _BudgetSocket:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def send(self, payload: str) -> None:
            req = json.loads(payload)
            rid = req["requestId"]
            if "subscribeAuthentication" in req:
                self._msgs.append({"requestId": rid, "dataAuthentication": {"secondsToLive": 300}})
            elif "listTimeseries" in req:
                self._msgs.append({"requestId": rid, "dataTimeseries": {"date": "2026-06-02", "close": 50.0}})
                self._msgs.append({"requestId": rid, "isComplete": True})

        def recv(self, timeout: float = 10.0) -> str:
            recv_timeouts.append(timeout)
            return json.dumps(self._msgs.pop(0))

    def _fake_get(url: str, **_kw: Any) -> bytes:
        if url == BF_HOME:
            return b'<script src="main.syn1.js"></script>'
        if url.endswith("main.syn1.js"):
            return b'tracing:{salt:"syn-salt"},mds:{tracingId:"syn-trace"}'
        if url == BF_TOKEN_URL:
            return b'{"token":"syn-guest-tok"}'
        raise AssertionError(f"Unexpected URL: {url}")

    def _fake_ws(url: str, **kwargs: Any) -> _BudgetSocket:
        ws_open_kwargs.update(kwargs)
        return _BudgetSocket()

    src = BoerseFrankfurtSource(get_bytes=_fake_get, ws_connect=_fake_ws, ws_deadline_seconds=45.0)
    with http_budget(timeout=3.5):
        data = src.fetch_data(
            "price_history",
            {"isin": "DE0000000001", "mic": "XETR", "minDate": "2026-06-01", "maxDate": "2026-06-03"},
        )
    assert data["totalCount"] == 1
    assert ws_open_kwargs["open_timeout"] <= 3.5
    assert recv_timeouts and all(t <= 3.5 for t in recv_timeouts)


def test_boerse_frankfurt_parser_no_fabrication_and_row_audit() -> None:
    # Missing OHLC and volume must remain None (not fabricated as close / 0.0)
    batch = parse_boerse_frankfurt_snapshot(
        [{"date": "2026-06-02", "close": 42.5}],
        "XETR:DE0000000001:EUR",
        start=date(2026, 6, 1),
        end=date(2026, 6, 5),
    )
    assert len(batch.bars) == 1
    bar = batch.bars[0]
    assert bar.close == 42.5
    assert bar.open is None
    assert bar.high is None
    assert bar.low is None
    assert bar.volume is None

    # Valid empty window -> ProviderNoDataError
    with pytest.raises(ProviderNoDataError):
        parse_boerse_frankfurt_snapshot(
            [],
            "XETR:DE0000000001:EUR",
            start=date(2026, 6, 1),
            end=date(2026, 6, 5),
        )

    # Valid rows outside window -> ProviderNoDataError
    with pytest.raises(ProviderNoDataError):
        parse_boerse_frankfurt_snapshot(
            [{"date": "2026-05-20", "close": 40.0}],
            "XETR:DE0000000001:EUR",
            start=date(2026, 6, 1),
            end=date(2026, 6, 5),
        )

    # Structurally broken rows -> ProviderSchemaError (and NOT ProviderNoDataError)
    with pytest.raises(ProviderSchemaError) as exc_bad_row:
        parse_boerse_frankfurt_snapshot(
            [{"unexpected": "schema"}],
            "XETR:DE0000000001:EUR",
            start=date(2026, 6, 1),
            end=date(2026, 6, 5),
        )
    assert not isinstance(exc_bad_row.value, ProviderNoDataError)

    with pytest.raises(ProviderSchemaError) as exc_bad_num:
        parse_boerse_frankfurt_snapshot(
            [{"date": "2026-06-02", "close": "corrupt"}],
            "XETR:DE0000000001:EUR",
            start=date(2026, 6, 1),
            end=date(2026, 6, 5),
        )
    assert not isinstance(exc_bad_num.value, ProviderNoDataError)


# ---------------------------------------------------------------------------
# 4. Symbology bounded module-level executor & _search_nasdaq fallback
# ---------------------------------------------------------------------------


def test_symbology_resolve_reuses_bounded_module_executor(monkeypatch: pytest.MonkeyPatch) -> None:
    created = 0

    def _forbidden_ctor(*args: Any, **kwargs: Any) -> Any:
        nonlocal created
        created += 1
        raise AssertionError("resolve() must reuse module-level executor, not construct ThreadPoolExecutor")

    assert hasattr(symbology_mod, "_RESOLVE_EXECUTOR")
    assert symbology_mod._RESOLVE_EXECUTOR._max_workers == 3
    monkeypatch.setattr(symbology_mod, "ThreadPoolExecutor", _forbidden_ctor)

    for _ in range(3):
        cands = resolve("SYN1", get_bytes=lambda *a, **kw: b'{"data":[]}')
        assert cands == []
    assert created == 0


def test_search_nasdaq_fallback_sends_headers_and_propagates_no_answer() -> None:
    seen_calls: list[tuple[str, dict[str, str] | None]] = []

    def _fake_get_ok(url: str, *, headers: dict[str, str] | None = None, timeout: float = 10.0) -> bytes:
        seen_calls.append((url, headers))
        if "slookup" in url:
            return b'{"data": []}'
        if "assetclass=stocks" in url:
            return json.dumps(
                {
                    "data": {
                        "symbol": "SYNT",
                        "exchange": "NASDAQ-GS",
                        "companyName": "Synthetic Tech Inc",
                    }
                }
            ).encode("utf-8")
        return b'{"data": {}}'

    cands = _search_nasdaq("SYNT", get_bytes=_fake_get_ok)
    assert len(cands) == 1
    assert cands[0].instrument_id == "XNAS:SYNT:USD"
    assert len(seen_calls) == 2
    fallback_headers = seen_calls[1][1]
    assert fallback_headers is not None
    for key in ("User-Agent", "Accept", "Origin", "Referer"):
        assert fallback_headers.get(key)

    # Propagates ProviderUnavailableError / ProviderRateLimitError instead of swallowing
    for err in (ProviderUnavailableError("upstream 503"), ProviderRateLimitError("HTTP 429")):

        def _fake_get_fail(
            url: str, *, headers: dict[str, str] | None = None, timeout: float = 10.0, _err: Exception = err
        ) -> bytes:
            if "slookup" in url:
                return b'{"data": []}'
            raise _err

        with pytest.raises(type(err)):
            _search_nasdaq("SYNT", get_bytes=_fake_get_fail)
