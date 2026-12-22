"""Pure-Python domain models, closed vocabularies, and typed errors for eod-market-data."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date
from typing import Any

PRICE_UNITS: frozenset[str] = frozenset({"currency", "pct_of_par", "yield_pct", "index"})
ADJUSTMENT_BASES: frozenset[str] = frozenset({"unadjusted", "split_adjusted"})
POINT_FIELDS: frozenset[str] = frozenset(
    {
        "fx_rate",
        "yield_pct",
        "clean_price_pct",
        "nav",
        "market_cap",
        "shares_outstanding",
        "ytm_pct",
    }
)
# How to read `value` for each point field. Yields are fractions despite the historical `_pct` suffix.
POINT_FIELD_UNITS: dict[str, str] = {
    "fx_rate": "quote_per_base",
    "yield_pct": "decimal_fraction",
    "ytm_pct": "decimal_fraction",
    "clean_price_pct": "percent_of_par",
    "nav": "currency",
    "market_cap": "currency",
    "shares_outstanding": "shares",
}
NEGATIVE_ALLOWED_FIELDS: frozenset[str] = frozenset({"yield_pct", "ytm_pct"})
ACTION_KINDS: frozenset[str] = frozenset({"split", "dividend"})
ACTION_UNIT_BASES: frozenset[str] = frozenset({"as_traded", "split_adjusted"})
ACTION_STATUSES: frozenset[str] = frozenset({"announced", "effective", "cancelled"})


class MarketDataError(Exception):
    """Base typed error with a closed machine-readable code."""

    code: str = "market_data_error"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code


class ValidationError(MarketDataError):
    code = "validation_error"


class InstrumentNotFoundError(MarketDataError):
    code = "instrument_not_found"


class InvalidRangeError(MarketDataError):
    code = "invalid_range"


class BasisMismatchError(MarketDataError):
    code = "basis_mismatch"


class SnapshotError(MarketDataError):
    code = "snapshot_error"


class ProviderError(MarketDataError):
    code = "provider_error"


class ProviderSchemaError(ProviderError):
    code = "provider_schema_error"


class ProviderRateLimitError(ProviderError):
    code = "provider_rate_limit"


class ProviderNoDataError(ProviderSchemaError):
    """The provider answered correctly but has nothing (yet) for the requested dates.

    Subclasses `ProviderSchemaError` so callers written before 0.12 keep catching it.
    """

    code = "provider_no_data"


class ProviderUnavailableError(ProviderError):
    code = "provider_unavailable"

    def __init__(self, message: str, *, code: str | None = None, status_code: int | None = None) -> None:
        super().__init__(message, code=code)
        self.status_code = status_code


def _require_non_empty(value: str, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{name} must be a non-empty string")
    return value.strip()


def _require_finite(value: float, name: str, *, positive: bool = False, non_negative: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError(f"{name} must be numeric")
    f = float(value)
    if not math.isfinite(f):
        raise ValidationError(f"{name} must be finite")
    if positive and f <= 0:
        raise ValidationError(f"{name} must be > 0")
    if non_negative and f < 0:
        raise ValidationError(f"{name} must be >= 0")
    return f


def _coerce_date(value: date | str, name: str) -> date:
    if isinstance(value, date) and not hasattr(value, "hour"):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError as exc:
            raise ValidationError(f"{name} must be ISO YYYY-MM-DD: {value!r}") from exc
    raise ValidationError(f"{name} must be a date or ISO date string")


@dataclass(frozen=True)
class Instrument:
    """Canonical listing or series metadata keyed by an opaque caller-assigned slug."""

    instrument_id: str
    kind: str
    price_unit: str = "currency"
    currency: str = ""
    mic: str | None = None
    name: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "instrument_id", _require_non_empty(self.instrument_id, "instrument_id"))
        object.__setattr__(self, "kind", _require_non_empty(self.kind, "kind"))
        if self.price_unit not in PRICE_UNITS:
            raise ValidationError(f"Unsupported price_unit: {self.price_unit!r}")
        if self.currency:
            ccy = self.currency.strip().upper()
            if ccy in {"GBX", "GBP_PENCE", "ZAC", "ILA"} or len(ccy) != 3 or not ccy.isalpha():
                raise ValidationError(
                    f"currency must be an ISO-4217 major unit (never minor sub-unit): {self.currency!r}"
                )
            object.__setattr__(self, "currency", ccy)
        if self.mic is not None:
            mic = self.mic.strip().upper()
            object.__setattr__(self, "mic", mic or None)


@dataclass(frozen=True)
class Identifier:
    """Time-bounded external identifier or provider symbol mapping for an instrument."""

    instrument_id: str
    scheme: str
    value: str
    valid_from: str = "1900-01-01"
    config: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "instrument_id", _require_non_empty(self.instrument_id, "instrument_id"))
        object.__setattr__(self, "scheme", _require_non_empty(self.scheme, "scheme"))
        object.__setattr__(self, "value", _require_non_empty(self.value, "value"))
        _coerce_date(self.valid_from, "valid_from")


@dataclass(frozen=True)
class Bar:
    """Atomic EOD OHLCV observation from a single provider. Missing fields MUST be None."""

    instrument_id: str
    trade_date: date
    provider: str
    close: float
    basis: str
    open: float | None = None
    high: float | None = None
    low: float | None = None
    volume: float | None = None
    is_final: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "instrument_id", _require_non_empty(self.instrument_id, "instrument_id"))
        object.__setattr__(self, "trade_date", _coerce_date(self.trade_date, "trade_date"))
        object.__setattr__(self, "provider", _require_non_empty(self.provider, "provider"))
        c = _require_finite(self.close, "close", positive=True)
        object.__setattr__(self, "close", c)
        if self.basis not in ADJUSTMENT_BASES:
            raise ValidationError(f"Unsupported adjustment basis: {self.basis!r}")
        o = _require_finite(self.open, "open", positive=True) if self.open is not None else None
        h = _require_finite(self.high, "high", positive=True) if self.high is not None else None
        lo = _require_finite(self.low, "low", positive=True) if self.low is not None else None
        v = _require_finite(self.volume, "volume", non_negative=True) if self.volume is not None else None
        if h is not None and lo is not None and lo > h:
            raise ValidationError(f"low ({lo}) > high ({h})")
        if h is not None and c > h:
            raise ValidationError(f"close ({c}) > high ({h})")
        if lo is not None and c < lo:
            raise ValidationError(f"close ({c}) < low ({lo})")
        object.__setattr__(self, "open", o)
        object.__setattr__(self, "high", h)
        object.__setattr__(self, "low", lo)
        object.__setattr__(self, "volume", v)


@dataclass(frozen=True)
class Point:
    """Dated scalar fact (FX rate, yield curve tenor, bond clean price, NAV, market cap)."""

    series_id: str
    trade_date: date
    provider: str
    field: str
    value: float
    is_final: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "series_id", _require_non_empty(self.series_id, "series_id"))
        object.__setattr__(self, "trade_date", _coerce_date(self.trade_date, "trade_date"))
        object.__setattr__(self, "provider", _require_non_empty(self.provider, "provider"))
        if self.field not in POINT_FIELDS:
            raise ValidationError(f"Unsupported point field: {self.field!r}")
        val = _require_finite(self.value, "value", positive=self.field not in NEGATIVE_ALLOWED_FIELDS)
        object.__setattr__(self, "value", val)


@dataclass(frozen=True)
class CorporateAction:
    """Split (exact rational ratio_num/ratio_den) or cash dividend."""

    instrument_id: str
    action_date: date
    kind: str
    provider: str
    ratio_num: int | None = None
    ratio_den: int | None = None
    amount: float | None = None
    currency: str = ""
    unit_basis: str = "as_traded"
    pay_date: date | None = None
    status: str = "effective"

    def __post_init__(self) -> None:
        object.__setattr__(self, "instrument_id", _require_non_empty(self.instrument_id, "instrument_id"))
        object.__setattr__(self, "action_date", _coerce_date(self.action_date, "action_date"))
        object.__setattr__(self, "provider", _require_non_empty(self.provider, "provider"))
        if self.kind not in ACTION_KINDS:
            raise ValidationError(f"Unsupported corporate action kind: {self.kind!r}")
        if self.unit_basis not in ACTION_UNIT_BASES:
            raise ValidationError(f"Unsupported unit_basis: {self.unit_basis!r}")
        if self.status not in ACTION_STATUSES:
            raise ValidationError(f"Unsupported action status: {self.status!r}")
        if self.pay_date is not None:
            object.__setattr__(self, "pay_date", _coerce_date(self.pay_date, "pay_date"))
        if self.kind == "split":
            if (
                isinstance(self.ratio_num, bool)
                or isinstance(self.ratio_den, bool)
                or not isinstance(self.ratio_num, int)
                or not isinstance(self.ratio_den, int)
                or self.ratio_num <= 0
                or self.ratio_den <= 0
            ):
                raise ValidationError("Split requires positive integer ratio_num and ratio_den")
        else:
            amt = _require_finite(self.amount, "amount", positive=True) if self.amount is not None else None
            if amt is None:
                raise ValidationError("Dividend requires positive amount")
            object.__setattr__(self, "amount", amt)
            if not self.currency or len(self.currency.strip()) != 3:
                raise ValidationError("Dividend requires 3-letter ISO currency")
            object.__setattr__(self, "currency", self.currency.strip().upper())


@dataclass(frozen=True)
class ReplaceWindow:
    """Atomic replacement scope for a split_adjusted provider when a split occurs."""

    instrument_id: str
    provider: str
    start_date: date
    end_date: date

    def __post_init__(self) -> None:
        object.__setattr__(self, "instrument_id", _require_non_empty(self.instrument_id, "instrument_id"))
        object.__setattr__(self, "provider", _require_non_empty(self.provider, "provider"))
        s = _coerce_date(self.start_date, "start_date")
        e = _coerce_date(self.end_date, "end_date")
        if s > e:
            raise InvalidRangeError(f"replace window start ({s}) > end ({e})")
        object.__setattr__(self, "start_date", s)
        object.__setattr__(self, "end_date", e)


@dataclass(frozen=True)
class Batch:
    """Single transactional unit accepted by MarketDB.ingest()."""

    source: str
    bars: tuple[Bar, ...] = ()
    points: tuple[Point, ...] = ()
    actions: tuple[CorporateAction, ...] = ()
    instruments: tuple[Instrument, ...] = ()
    identifiers: tuple[Identifier, ...] = ()
    payload_sha256: str = ""
    replace_windows: tuple[ReplaceWindow, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "source", _require_non_empty(self.source, "source"))


@dataclass(frozen=True)
class IngestResult:
    run_id: int
    source: str
    instruments_upserted: int
    identifiers_upserted: int
    bars_upserted: int
    points_upserted: int
    actions_upserted: int
    bars_replaced: int


@dataclass(frozen=True)
class ResolvedBar:
    """Canonical bar returned by ReadStore after provider resolution and optional adjustment."""

    instrument_id: str
    trade_date: date
    provider: str
    basis: str
    currency: str
    price_unit: str
    open: float | None
    high: float | None
    low: float | None
    close: float
    volume: float | None
    is_final: bool
    adjustment_mode: str


@dataclass(frozen=True)
class ResolvedPoint:
    """Canonical dated scalar point returned by ReadStore after provider resolution."""

    series_id: str
    trade_date: date
    provider: str
    field: str
    value: float
    is_final: bool
