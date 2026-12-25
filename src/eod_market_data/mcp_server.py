"""Thin, mountable read-only MCP tool registration over QueryService (`eod-market-data[mcp]`)."""

from __future__ import annotations

import asyncio
import functools
import inspect
from collections.abc import Callable
from typing import Any

from . import __version__
from .service import DEFAULT_LIMIT, QueryService, execute_safe

READ_ONLY_ANNOTATIONS: dict[str, bool] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}


def _to_async(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap a sync tool handler in `asyncio.to_thread` while preserving signature and annotations for FastMCP."""

    @functools.wraps(fn)
    async def _async_wrapper(*args: Any, **kwargs: Any) -> Any:
        return await asyncio.to_thread(fn, *args, **kwargs)

    _async_wrapper.__signature__ = inspect.signature(fn)  # type: ignore[attr-defined]
    _async_wrapper.__annotations__ = dict(fn.__annotations__)
    return _async_wrapper


def _register_tool(server: Any, name: str, description: str, fn: Any) -> None:
    """Register a tool on FastMCP or any compatible MCP server object."""
    try:
        decorator = server.tool(name=name, description=description, annotations=READ_ONLY_ANNOTATIONS)
    except TypeError:
        decorator = server.tool(name=name, description=description)
    decorator(fn)


def register(
    server: Any,
    service: QueryService,
    *,
    prefix: str = "eod_",
    sync_status_fn: Callable[[], dict[str, Any]] | None = None,
    live_resolve_fn: Callable[[str], dict[str, Any] | None] | None = None,
    async_offload: bool = False,
) -> list[str]:
    """Mount read-only EOD market-data tools onto an MCP server instance.

    Returns the list of registered tool names. All tools return closed JSON envelopes
    (`{"ok": true, "data": ...}` or `{"ok": false, "error": {"code", "message"}}`).
    """
    registered: list[str] = []

    def get_status() -> dict[str, Any]:
        def _run() -> dict[str, Any]:
            summary = service.inspect()
            extra = sync_status_fn() if sync_status_fn is not None else {}
            return {"status": "ok", "version": __version__, **summary, **extra}

        return execute_safe(_run)

    def inspect_store() -> dict[str, Any]:
        return execute_safe(service.inspect)

    def search_store(query: str, kind: str | None = None, limit: int = 20) -> dict[str, Any]:
        return execute_safe(service.search, query, kind=kind, limit=limit)

    def get_any(query: str, on: str | None = None, providers: list[str] | None = None) -> dict[str, Any]:
        def _run() -> dict[str, Any]:
            res = service.get(query, on=on, providers=providers)
            if res.get("status") == "not_tracked" and live_resolve_fn is not None and providers is None and on is None:
                live = live_resolve_fn(query)
                if live is not None:
                    return live
            return res

        return execute_safe(_run)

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

    def get_latest(
        instrument_id: str,
        providers: list[str] | None = None,
        on: str | None = None,
    ) -> dict[str, Any]:
        return execute_safe(service.get_latest, instrument_id, providers=providers, on=on)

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

    specs: list[tuple[str, str, Callable[..., Any]]] = []
    if sync_status_fn is not None:
        specs.append(
            (
                f"{prefix}status",
                "Report version, DB summary, and data freshness per source ('degraded' when a source is overdue).",
                get_status,
            )
        )
    specs.extend(
        [
            (f"{prefix}inspect", "Summarize stored instruments, bars, points, and freshness.", inspect_store),
            (
                f"{prefix}search",
                "Search locally tracked instruments, identifiers, FX, curves, and commodities "
                "by name, ticker, or ISIN.",
                search_store,
            ),
            (
                f"{prefix}get",
                "Unified lookup by name, ticker, ISIN, FX pair, or curve ID across bars, points, FX, and yield curves.",
                get_any,
            ),
            (f"{prefix}list_instruments", "List stored instruments with pagination.", list_instruments),
            (
                f"{prefix}get_series",
                "Fetch resolved EOD OHLCV bars for an instrument. order='desc' returns the newest first.",
                get_series,
            ),
            (
                f"{prefix}get_latest",
                "Fetch the latest resolved EOD bar for an instrument (or on/before a date when 'on' is given).",
                get_latest,
            ),
            (
                f"{prefix}get_latest_batch",
                "Fetch latest resolved EOD bars for multiple instruments in a single call.",
                get_latest_batch,
            ),
            (
                f"{prefix}get_points",
                "Fetch dated scalar points for a series; read values with the returned unit "
                "(yields are decimal fractions: 0.05 = 5%). field='fx_rate' accepts any currency pair. "
                "order='desc' returns the newest first.",
                get_points,
            ),
            (
                f"{prefix}get_fx_rate",
                "Fetch an FX rate (direct, inverted, or single-hop pivot triangulated) on or before a date.",
                get_fx_rate,
            ),
            (
                f"{prefix}get_fx_rates",
                "Fetch multiple FX rates (e.g. ['EUR/USD', 'USD/CAD']) on or before a date in one call.",
                get_fx_rates,
            ),
            (
                f"{prefix}get_yield_curve",
                "Fetch all published tenors for a yield curve on or before a date, as decimal fractions (0.05 = 5%).",
                get_yield_curve,
            ),
        ]
    )
    for name, desc, fn in specs:
        handler = _to_async(fn) if async_offload else fn
        _register_tool(server, name, desc, handler)
        registered.append(name)
    return registered
