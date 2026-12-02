"""Tests for v0.8.0 egress transport hardening and standalone `eod-data-mcp` HTTP/ASGI server."""

from __future__ import annotations

import gzip
import io
import json
import urllib.error
import urllib.request
from datetime import date
from email.message import Message
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.testclient import TestClient

from eod_market_data import (
    Bar,
    Batch,
    Instrument,
    MarketDB,
    ProviderSchemaError,
    QueryService,
    ReadStore,
    ValidationError,
)
from eod_market_data.mcp_app import (
    MAX_HTTP_BODY_BYTES,
    _LiveFetchCache,
    build_http_app,
    create_mcp_server,
    parse_bearer_tokens,
)
from eod_market_data.sources.base import (
    ALLOWED_EGRESS_HOSTS,
    _decompress_bounded_gzip,
    _read_bounded,
    _validate_https_url,
    http_get_bytes,
    http_post_json_bytes,
)

TEST_BEARER = "t" * 40


def _seed_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "market.db"
    db = MarketDB(db_path)
    inst = Instrument(
        instrument_id="XNAS:AAPL",
        kind="equity",
        name="Apple Inc.",
        currency="USD",
        mic="XNAS",
    )
    bar = Bar(
        instrument_id="XNAS:AAPL",
        trade_date=date(2026, 3, 20),
        provider="nasdaq",
        basis="unadjusted",
        open=220.0,
        high=225.0,
        low=219.0,
        close=224.5,
        volume=1_000_000.0,
        is_final=True,
    )
    db.ingest(Batch(source="seed", instruments=(inst,), bars=(bar,)))
    return db_path


def _parse_mcp_response(resp: httpx.Response) -> dict[str, Any]:
    ct = resp.headers.get("content-type", "")
    if "text/event-stream" in ct:
        for line in resp.text.splitlines():
            if line.startswith("data: "):
                return json.loads(line[6:])
        raise AssertionError(f"No data line in SSE response: {resp.text!r}")
    return resp.json()


# ---------------------------------------------------------------------------
# Egress transport hardening tests
# ---------------------------------------------------------------------------


def test_validate_https_url_rejects_non_https_and_unlisted_host() -> None:
    with pytest.raises(ValidationError, match="https://"):
        _validate_https_url("http://cdn.cboe.com/data.csv")
    with pytest.raises(ValidationError, match="userinfo"):
        _validate_https_url("https://" + "u" + ":" + "p" + "@cdn.cboe.com/data.csv")
    with pytest.raises(ValidationError, match="443"):
        _validate_https_url("https://cdn.cboe.com:8443/data.csv")
    with pytest.raises(ValidationError, match="not in allowed egress hosts"):
        _validate_https_url("https://untrusted.example.invalid/data.csv")
    assert _validate_https_url("https://cdn.cboe.com/data.csv") == "https://cdn.cboe.com/data.csv"
    assert "api.openfigi.com" in ALLOWED_EGRESS_HOSTS


def test_http_get_blocks_cross_host_redirect(monkeypatch: pytest.MonkeyPatch) -> None:
    import eod_market_data.sources.base as base_mod

    # Exercise _NoRedirectHandler directly too
    hdrs = Message()
    hdrs["Location"] = "https://untrusted.example.invalid/evil"
    assert base_mod._NoRedirectHandler().redirect_request(None, None, 302, "Found", hdrs, hdrs["Location"]) is None

    def fake_open(req: urllib.request.Request, timeout: float = 20.0):
        raise urllib.error.HTTPError(req.full_url, 302, "Found", hdrs, None)

    monkeypatch.setattr(base_mod._NO_REDIRECT_OPENER, "open", fake_open)
    with pytest.raises(ValidationError, match="not in allowed egress hosts"):
        http_get_bytes("https://cdn.cboe.com/start", retries=0)


def test_http_get_allows_same_allowlist_redirect(monkeypatch: pytest.MonkeyPatch) -> None:
    import eod_market_data.sources.base as base_mod

    calls: list[tuple[str, dict[str, str]]] = []

    class FakeResp:
        def __init__(self) -> None:
            self.headers: dict[str, str] = {}
            self._done = False

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, size: int = -1) -> bytes:
            if not self._done:
                self._done = True
                return b"ok-data"
            return b""

    def fake_open(req: urllib.request.Request, timeout: float = 20.0):
        calls.append((req.full_url, dict(req.header_items())))
        if len(calls) == 1:
            hdrs = Message()
            hdrs["Location"] = "https://api.nasdaq.com/final"
            raise urllib.error.HTTPError(req.full_url, 302, "Found", hdrs, None)
        return FakeResp()

    monkeypatch.setattr(base_mod._NO_REDIRECT_OPENER, "open", fake_open)
    assert (
        http_get_bytes("https://cdn.cboe.com/start", headers={"Authorization": "Bearer secret"}, retries=0)
        == b"ok-data"
    )
    assert [u for u, _ in calls] == ["https://cdn.cboe.com/start", "https://api.nasdaq.com/final"]
    # Sensitive header stripped on cross-host redirect
    assert "Authorization" not in calls[1][1]


def test_read_bounded_and_gzip_bomb_cap() -> None:
    class OversizeResp:
        def __init__(self) -> None:
            self.headers = {"Content-Length": "100"}

        def read(self, size: int = -1) -> bytes:
            return b"x" * 100

    with pytest.raises(ProviderSchemaError, match="Content-Length exceeds"):
        _read_bounded(OversizeResp(), max_bytes=16)

    class StreamOversizeResp:
        def __init__(self) -> None:
            self.headers: dict[str, str] = {}
            self._buf = io.BytesIO(b"a" * 64)

        def read(self, size: int = -1) -> bytes:
            return self._buf.read(size)

    with pytest.raises(ProviderSchemaError, match="exceeds 16 bytes"):
        _read_bounded(StreamOversizeResp(), max_bytes=16)

    big_gz = gzip.compress(b"Z" * 1024)
    with pytest.raises(ProviderSchemaError, match="Decompressed gzip"):
        _decompress_bounded_gzip(big_gz, max_bytes=128)


def test_http_post_json_rejects_unlisted_host() -> None:
    with pytest.raises(ValidationError, match="not in allowed egress hosts"):
        http_post_json_bytes("https://untrusted.example.invalid/v3", {"a": 1})


# ---------------------------------------------------------------------------
# Bearer parsing & non-enumerable live cache tests
# ---------------------------------------------------------------------------


def test_parse_bearer_tokens_validation() -> None:
    with pytest.raises(ValueError, match="required"):
        parse_bearer_tokens(None)
    with pytest.raises(ValueError, match="at least 32"):
        parse_bearer_tokens("too-short")
    toks = parse_bearer_tokens(f"{TEST_BEARER}, {'b' * 36}")
    assert len(toks) == 2


def test_live_fetch_cache_is_bounded_and_non_enumerable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache = _LiveFetchCache(max_entries=2, ttl_seconds=60.0)
    cache.put("a", {"v": 1})
    cache.put("b", {"v": 2})
    cache.put("c", {"v": 3})
    assert cache.get("a") is None
    assert cache.get("b") == {"v": 2}
    assert cache.get("c") == {"v": 3}

    db_path = _seed_db(tmp_path)
    ro = ReadStore.open(db_path)
    qs = QueryService(ro)

    # Stub live fetch to return a bar for an untracked query without touching SQLite
    import eod_market_data.mcp_app as mcp_app_mod

    monkeypatch.setattr(
        mcp_app_mod,
        "_live_fetch_candidate",
        lambda q, *, cache: {
            "status": "ok",
            "type": "bar",
            "source": "live_cache",
            "instrument_id": "XLON:SHEL",
            "bar": {"date": "2026-03-20", "close": 2800.0},
        },
    )
    mcp = create_mcp_server(qs, allow_live_fetch=True)
    app = build_http_app(mcp, bearer_tokens=(TEST_BEARER,), allowed_hosts=["127.0.0.1", "localhost"])

    with TestClient(app, base_url="http://127.0.0.1:8080") as client:
        headers = {
            "Authorization": f"Bearer {TEST_BEARER}",
            "Accept": "application/json, text/event-stream",
        }
        # Live lookup succeeds via live_cache
        r1 = client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "eod_get", "arguments": {"query": "SHEL"}},
            },
        )
        assert r1.status_code == 200
        body1 = _parse_mcp_response(r1)
        text1 = body1["result"]["content"][0]["text"]
        assert "live_cache" in text1
        assert "XLON:SHEL" in text1

        # Subsequent eod_list_instruments MUST NOT contain XLON:SHEL (zero cross-caller leakage)
        r2 = client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "eod_list_instruments", "arguments": {}},
            },
        )
        assert r2.status_code == 200
        text2 = _parse_mcp_response(r2)["result"]["content"][0]["text"]
        assert "XNAS:AAPL" in text2
        assert "XLON:SHEL" not in text2


# ---------------------------------------------------------------------------
# ASGI HTTP guard + MCP Streamable HTTP wire-protocol tests
# ---------------------------------------------------------------------------


def test_http_app_guards_and_mcp_wire_protocol(tmp_path: Path) -> None:
    db_path = _seed_db(tmp_path)
    ro = ReadStore.open(db_path)
    qs = QueryService(ro)
    mcp = create_mcp_server(qs, allow_live_fetch=False)
    app = build_http_app(mcp, bearer_tokens=(TEST_BEARER,), allowed_hosts=["127.0.0.1", "localhost"])

    with TestClient(app, base_url="http://127.0.0.1:8080") as client:
        # 1. Anonymous /health returns 200
        h = client.get("/health")
        assert h.status_code == 200
        assert h.json()["status"] == "ok"

        # 2. Disallowed & malformed Host returns 403/400
        bad_host = client.post(
            "/mcp",
            headers={"Host": "evil.example", "Authorization": f"Bearer {TEST_BEARER}"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert bad_host.status_code == 403
        for malformed_host in ("localhost:evil" + "@evil.example", "[::1]anything", "localhost:99999"):
            mh = client.post(
                "/mcp",
                headers={"Host": malformed_host, "Authorization": f"Bearer {TEST_BEARER}"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            assert mh.status_code == 400

        # 3. Disallowed & malformed Origin returns 403
        for bad_orig in ("https://evil.example", "https://localhost:80@evil.example", "localhost"):
            bo = client.post(
                "/mcp",
                headers={"Origin": bad_orig, "Authorization": f"Bearer {TEST_BEARER}"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            assert bo.status_code == 403

        # 4. Missing or wrong bearer returns 401
        no_auth = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert no_auth.status_code == 401
        wrong_auth = client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {'x' * 40}"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert wrong_auth.status_code == 401

        # 5. Oversize or non-numeric Content-Length returns 413 / 400
        oversize = client.post(
            "/mcp",
            headers={
                "Authorization": f"Bearer {TEST_BEARER}",
                "Content-Length": str(MAX_HTTP_BODY_BYTES + 1),
            },
            content=b"{}",
        )
        assert oversize.status_code == 413
        bad_cl = client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {TEST_BEARER}", "Content-Length": "abc"},
            content=b"{}",
        )
        assert bad_cl.status_code == 400

        # 6. Real MCP initialize + tools/list + tools/call over Streamable HTTP
        ok_headers = {
            "Authorization": f"Bearer {TEST_BEARER}",
            "Accept": "application/json, text/event-stream",
        }
        init_resp = client.post(
            "/mcp",
            headers=ok_headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest", "version": "1.0"},
                },
            },
        )
        assert init_resp.status_code == 200
        init_data = _parse_mcp_response(init_resp)
        assert init_data["result"]["serverInfo"]["name"] == "eod-market-data"

        list_resp = client.post(
            "/mcp",
            headers=ok_headers,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        assert list_resp.status_code == 200
        tool_names = {t["name"] for t in _parse_mcp_response(list_resp)["result"]["tools"]}
        assert {"eod_status", "eod_search", "eod_get", "eod_list_instruments", "eod_get_latest_batch"} <= tool_names
        assert len(tool_names) == 12

        status_resp = client.post(
            "/mcp",
            headers=ok_headers,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "eod_status", "arguments": {}},
            },
        )
        assert status_resp.status_code == 200
        status_text = _parse_mcp_response(status_resp)["result"]["content"][0]["text"]
        assert '"status": "ok"' in status_text or '"status":"ok"' in status_text

        search_resp = client.post(
            "/mcp",
            headers=ok_headers,
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "eod_search", "arguments": {"query": "Apple"}},
            },
        )
        assert search_resp.status_code == 200
        assert "XNAS:AAPL" in _parse_mcp_response(search_resp)["result"]["content"][0]["text"]


def test_asgi_closes_websocket_and_aborts_on_disconnect(tmp_path: Path) -> None:
    import asyncio

    db_path = _seed_db(tmp_path)
    qs = QueryService(ReadStore.open(db_path))
    mcp = create_mcp_server(qs, allow_live_fetch=False)
    app = build_http_app(mcp, bearer_tokens=(TEST_BEARER,), allowed_hosts=["127.0.0.1", "localhost"])

    async def _run() -> None:
        sent_ws: list[dict[str, Any]] = []

        async def recv_noop() -> dict[str, Any]:
            return {"type": "websocket.disconnect"}

        async def send_ws(msg: dict[str, Any]) -> None:
            sent_ws.append(msg)

        await app({"type": "websocket", "path": "/mcp", "headers": []}, recv_noop, send_ws)
        assert sent_ws == [{"type": "websocket.close", "code": 1008}]

        sent_http: list[dict[str, Any]] = []

        async def recv_disconnect() -> dict[str, Any]:
            return {"type": "http.disconnect"}

        async def send_http(msg: dict[str, Any]) -> None:
            sent_http.append(msg)

        await app(
            {
                "type": "http",
                "method": "POST",
                "path": "/mcp",
                "headers": [
                    (b"host", b"127.0.0.1:8080"),
                    (b"authorization", f"Bearer {TEST_BEARER}".encode()),
                ],
            },
            recv_disconnect,
            send_http,
        )
        assert sent_http == []

        # Non-ASCII raw Authorization header must return 401 (never TypeError 500)
        sent_non_ascii: list[dict[str, Any]] = []

        async def send_non_ascii(msg: dict[str, Any]) -> None:
            sent_non_ascii.append(msg)

        await app(
            {
                "type": "http",
                "method": "POST",
                "path": "/mcp",
                "headers": [
                    (b"host", b"127.0.0.1:8080"),
                    (b"authorization", b"Bearer \xe9" + b"x" * 40),
                ],
            },
            recv_disconnect,
            send_non_ascii,
        )
        assert sent_non_ascii[0]["status"] == 401

        # Latin-1 superscript digit in Content-Length must return 400 (never ValueError 500)
        sent_bad_cl: list[dict[str, Any]] = []

        async def send_bad_cl(msg: dict[str, Any]) -> None:
            sent_bad_cl.append(msg)

        await app(
            {
                "type": "http",
                "method": "POST",
                "path": "/mcp",
                "headers": [
                    (b"host", b"127.0.0.1:8080"),
                    (b"authorization", f"Bearer {TEST_BEARER}".encode()),
                    (b"content-length", b"\xb2"),
                ],
            },
            recv_disconnect,
            send_bad_cl,
        )
        assert sent_bad_cl[0]["status"] == 400

    asyncio.run(_run())
