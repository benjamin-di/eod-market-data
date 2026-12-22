"""Thin, mountable read-only MCP tool registration over QueryService (`eod-market-data[mcp]`)."""

from __future__ import annotations

from typing import Any

from .service import DEFAULT_LIMIT, QueryService, execute_safe

READ_ONLY_ANNOTATIONS: dict[str, bool] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}


def _register_tool(server: Any, name: str, description: str, fn: Any) -> None:
    """Register a tool on FastMCP or any compatible MCP server object."""
    try:
        decorator = server.tool(name=name, description=description, annotations=READ_ONLY_ANNOTATIONS)
    except TypeError:
        decorator = server.tool(name=name, description=description)
    decorator(fn)


def register(server: Any, service: QueryService, *, prefix: str = "eod_") -> list[str]:
    """Mount read-only EOD market-data tools onto an MCP server instance.

    Returns the list of registered tool names. All tools return closed JSON envelopes
    (`{"ok": true, "data": ...}` or `{"ok": false, "error": {"code", "message"}}`).
    """
    registered: list[str] = []

    def inspect_store() -> dict[str, Any]:
        return execute_safe(service.inspect)

    def search_store(query: str, kind: str | None = None, limit: int = 20) -> dict[str, Any]:
        return execute_safe(service.search, query, kind=kind, limit=limit)

    def get_any(query: str, on: str | None = None, providers: list[str] | None = None) -> dict[str, Any]:
        return execute_safe(service.get, query, on=on, providers=providers)

    def list_instruments(
        kind: str | None = None,
        limit: int = 100,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        return execute_safe(service.list_instruments, kind=kind, limit=limit, cursor=cursor)

    def get_series(
        instrument_id: str,
        start: str | None = None,
        end: str | None = None,
        providers: list[str] | None = None,
        adjustment: str = "split",
        limit: int = DEFAULT_LIMIT,
        cursor: str | None = None,
        order: str = "asc",
    ) -> dict[str, Any]:
        return execute_safe(
            service.get_series,
            instrument_id,
            start=start,
            end=end,
            providers=providers,
            adjustment=adjustment,
            limit=limit,
            cursor=cursor,
            order=order,
        )

    def get_latest(instrument_id: str, providers: list[str] | None = None) -> dict[str, Any]:
        return execute_safe(service.get_latest, instrument_id, providers=providers)

    def get_latest_batch(instrument_ids: list[str], providers: list[str] | None = None) -> dict[str, Any]:
        return execute_safe(service.get_latest_batch, instrument_ids, providers=providers)

    def get_points(
        series_id: str,
        field: str,
        start: str | None = None,
        end: str | None = None,
        providers: list[str] | None = None,
        limit: int = DEFAULT_LIMIT,
        cursor: str | None = None,
        order: str = "asc",
    ) -> dict[str, Any]:
        return execute_safe(
            service.get_points,
            series_id,
            field,
            start=start,
            end=end,
            providers=providers,
            limit=limit,
            cursor=cursor,
            order=order,
        )

    def get_fx_rate(
        base_ccy: str,
        quote_ccy: str,
        on: str,
        providers: list[str] | None = None,
        max_staleness_days: int = 7,
    ) -> dict[str, Any]:
        return execute_safe(
            service.get_fx_rate,
            base_ccy,
            quote_ccy,
            on,
            providers=providers,
            max_staleness_days=max_staleness_days,
        )

    def get_fx_rates(
        pairs: list[str],
        on: str,
        providers: list[str] | None = None,
        max_staleness_days: int = 7,
    ) -> dict[str, Any]:
        return execute_safe(
            service.get_fx_rates,
            pairs,
            on,
            providers=providers,
            max_staleness_days=max_staleness_days,
        )

    def get_yield_curve(
        curve_id: str,
        on: str,
        providers: list[str] | None = None,
        max_staleness_days: int = 7,
    ) -> dict[str, Any]:
        return execute_safe(
            service.get_yield_curve,
            curve_id,
            on,
            providers=providers,
            max_staleness_days=max_staleness_days,
        )

    specs = [
        (f"{prefix}inspect", "Summarize stored instruments, bars, points, and freshness.", inspect_store),
        (
            f"{prefix}search",
            "Search locally tracked instruments, identifiers, FX, curves, and commodities by name, ticker, or ISIN.",
            search_store,
        ),
        (
            f"{prefix}get",
            "Unified lookup by name, ticker, ISIN, FX pair, or curve ID across bars, points, FX, and yield curves.",
            get_any,
        ),
        (f"{prefix}list_instruments", "List stored instruments with pagination.", list_instruments),
        (f"{prefix}get_series", "Fetch resolved EOD OHLCV bars for an instrument.", get_series),
        (f"{prefix}get_latest", "Fetch the latest resolved EOD bar for an instrument.", get_latest),
        (
            f"{prefix}get_latest_batch",
            "Fetch latest resolved EOD bars for multiple instruments in a single call.",
            get_latest_batch,
        ),
        (
            f"{prefix}get_points",
            "Fetch dated scalar points (bond clean_price_pct, yield_pct, fx_rate, etc.) for a series.",
            get_points,
        ),
        (f"{prefix}get_fx_rate", "Fetch an FX rate (direct or inverted) on or before a date.", get_fx_rate),
        (
            f"{prefix}get_fx_rates",
            "Fetch multiple FX rates (e.g. ['EUR/USD', 'USD/CAD']) on or before a date in one call.",
            get_fx_rates,
        ),
        (
            f"{prefix}get_yield_curve",
            "Fetch all published tenors for a yield curve on or before a date.",
            get_yield_curve,
        ),
    ]
    for name, desc, fn in specs:
        _register_tool(server, name, desc, fn)
        registered.append(name)
    return registered
