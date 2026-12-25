"""Zero-dependency EOD market-data SQLite foundation, official exchange feeds, and MCP-ready QueryService."""

from __future__ import annotations

from typing import Any

from .actions import adjust_bars, split_divisors
from .db import MarketDB
from .models import (
    ADJUSTMENT_BASES,
    POINT_FIELD_UNITS,
    POINT_FIELDS,
    PRICE_UNITS,
    Bar,
    BasisMismatchError,
    Batch,
    CorporateAction,
    Identifier,
    IngestResult,
    Instrument,
    InstrumentNotFoundError,
    InvalidRangeError,
    MarketDataError,
    Point,
    ProviderError,
    ProviderNoDataError,
    ProviderRateLimitError,
    ProviderSchemaError,
    ProviderUnavailableError,
    ReplaceWindow,
    ResolvedBar,
    ResolvedPoint,
    SnapshotError,
    ValidationError,
)
from .read import ReadStore
from .service import QueryService

__version__ = "0.13.1"

__all__ = [
    "ADJUSTMENT_BASES",
    "POINT_FIELDS",
    "POINT_FIELD_UNITS",
    "PRICE_UNITS",
    "Bar",
    "BasisMismatchError",
    "Batch",
    "CorporateAction",
    "Identifier",
    "IngestResult",
    "Instrument",
    "InstrumentNotFoundError",
    "InvalidRangeError",
    "MarketDB",
    "MarketDataError",
    "Point",
    "ProviderError",
    "ProviderNoDataError",
    "ProviderRateLimitError",
    "ProviderSchemaError",
    "ProviderUnavailableError",
    "QueryService",
    "ReadStore",
    "ReplaceWindow",
    "ResolvedBar",
    "ResolvedPoint",
    "SnapshotError",
    "ValidationError",
    "__version__",
    "adjust_bars",
    "split_divisors",
]


def __getattr__(name: str) -> Any:
    """Lazy-load optional or legacy v0.1 submodules without pulling third-party deps into core."""
    if name in {"calendar", "fx_backfill", "providers", "splits", "store", "universe"}:
        import importlib

        return importlib.import_module(f"{__name__}.{name}")
    if name in {
        "HISTORY_COLS",
        "read_history_df",
        "series_columns",
        "series_matrix",
        "upsert_series",
        "write_history_df",
    }:
        from . import store

        return getattr(store, name)
    if name in {"Security", "UniverseConfig", "load_universe"}:
        from . import universe

        return getattr(universe, name)
    if name in {"GapFillProvider", "ProviderRegistry"}:
        from .providers import base

        return getattr(base, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
