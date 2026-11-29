"""Canonical EOD market-data CSV store, exchange calendars, split guards, and providers."""

from . import calendar, fx_backfill, providers, splits, store, universe
from .providers.base import GapFillProvider, ProviderRegistry
from .store import HISTORY_COLS, read_history_df, series_columns, series_matrix, upsert_series, write_history_df
from .universe import Security, UniverseConfig, load_universe

__version__ = "0.1.0"

__all__ = [
    "HISTORY_COLS",
    "GapFillProvider",
    "ProviderRegistry",
    "Security",
    "UniverseConfig",
    "__version__",
    "calendar",
    "fx_backfill",
    "load_universe",
    "providers",
    "read_history_df",
    "series_columns",
    "series_matrix",
    "splits",
    "store",
    "universe",
    "upsert_series",
    "write_history_df",
]
