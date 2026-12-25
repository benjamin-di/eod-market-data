"""Keyed Twelve Data FX & equity sources (instance-scoped rate limiter, stdlib only)."""

from __future__ import annotations

import json
import math
import os
from datetime import UTC, date, datetime, time, timedelta
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from ..models import (
    Bar,
    Batch,
    Point,
    ProviderNoDataError,
    ProviderRateLimitError,
    ProviderSchemaError,
    ProviderUnavailableError,
    ValidationError,
)
from .base import FetchTask, RateLimiter, RowAudit, http_get_bytes, sha256_bytes

TWELVEDATA_BASE = "https://api.twelvedata.com/time_series"
_NY_TZ = ZoneInfo("America/New_York")
_SPOT_METAL_META: dict[str, dict[str, str]] = {
    "XAU/USD": {
        "symbol": "XAU/USD",
        "interval": "1h",
        "currency_base": "Gold Spot",
        "currency_quote": "US Dollar",
        "type": "Precious Metal",
    },
    "XAG/USD": {
        "symbol": "XAG/USD",
        "interval": "1h",
        "currency_base": "Silver Spot",
        "currency_quote": "US Dollar",
        "type": "Precious Metal",
    },
}


def _opt_float(raw: object) -> float | None:
    if raw is None or raw == "" or isinstance(raw, bool):
        return None
    try:
        val = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) else None


def parse_twelvedata_fx(
    payload: dict,
    *,
    series_id: str,
    start: date,
    end: date,
    payload_sha256: str = "",
) -> Batch:
    if not isinstance(payload, dict) or payload.get("status") == "error" or "values" not in payload:
        code = payload.get("code") if isinstance(payload, dict) else None
        if code == 429:
            raise ProviderRateLimitError("Twelve Data FX rate limit exceeded")
        raise ProviderSchemaError(f"Twelve Data FX invalid payload (code={code})")
    values = payload.get("values")
    if not isinstance(values, list):
        raise ProviderSchemaError("Twelve Data FX 'values' must be a list")
    points: list[Point] = []
    audit = RowAudit()
    for bar in values:
        if not isinstance(bar, dict) or "datetime" not in bar:
            audit.rejected += 1
            continue
        try:
            d = date.fromisoformat(str(bar["datetime"])[:10])
        except ValueError:
            audit.rejected += 1
            continue
        if not (start <= d <= end):
            audit.understood += 1
            continue
        if "close" not in bar:
            audit.rejected += 1
            continue
        close = audit.number(bar.get("close"), positive=True)
        if close is not None:
            points.append(Point(series_id=series_id, trade_date=d, provider="twelvedata", field="fx_rate", value=close))
    if not points:
        raise audit.empty_error(
            f"Twelve Data FX returned no observations for {series_id} in {start}..{end}",
            nothing_sent=len(values) == 0,
        )
    return Batch(source="twelvedata", points=tuple(points), payload_sha256=payload_sha256)


def parse_twelvedata_bars(
    payload: dict,
    *,
    instrument_id: str,
    start: date,
    end: date,
    payload_sha256: str = "",
) -> Batch:
    if not isinstance(payload, dict) or payload.get("status") == "error" or "values" not in payload:
        code = payload.get("code") if isinstance(payload, dict) else None
        if code == 429:
            raise ProviderRateLimitError("Twelve Data equity rate limit exceeded")
        raise ProviderSchemaError(f"Twelve Data equity invalid payload (code={code})")
    values = payload.get("values")
    if not isinstance(values, list):
        raise ProviderSchemaError("Twelve Data equity 'values' must be a list")
    bars: list[Bar] = []
    audit = RowAudit()
    for row in values:
        if not isinstance(row, dict) or "datetime" not in row:
            audit.rejected += 1
            continue
        try:
            d = date.fromisoformat(str(row["datetime"])[:10])
        except ValueError:
            audit.rejected += 1
            continue
        if not (start <= d <= end):
            audit.understood += 1
            continue
        if "close" not in row:
            audit.rejected += 1
            continue
        close = audit.number(row.get("close"), positive=True)
        if close is None:
            continue
        open_val = _opt_float(row.get("open"))
        high = _opt_float(row.get("high"))
        low = _opt_float(row.get("low"))
        vol = _opt_float(row.get("volume"))
        bars.append(
            Bar(
                instrument_id=instrument_id,
                trade_date=d,
                provider="twelvedata",
                open=open_val if (open_val is not None and open_val > 0) else None,
                high=high if (high is not None and high > 0) else None,
                low=low if (low is not None and low > 0) else None,
                close=close,
                volume=vol if (vol is not None and vol >= 0) else None,
                basis="split_adjusted",
            )
        )
    if not bars:
        raise audit.empty_error(
            f"Twelve Data equity returned no observations for {instrument_id} in {start}..{end}",
            nothing_sent=len(values) == 0,
        )
    bars.sort(key=lambda b: b.trade_date)
    return Batch(source="twelvedata", bars=tuple(bars), payload_sha256=payload_sha256)


class TwelveDataFxSource:
    """Instance-scoped Twelve Data EOD FX PullSource (`EUR/USD` -> `eod_points`)."""

    name = "twelvedata"
    basis = "unadjusted"
    granularity = "symbol_range"

    def __init__(
        self,
        *,
        api_key: str | None = None,
        limiter: RateLimiter | None = None,
        get_bytes=http_get_bytes,
    ) -> None:
        self._api_key = api_key
        self.limiter = limiter or RateLimiter(max_calls=8, window_seconds=60.0)
        self._get_bytes = get_bytes

    def _key(self) -> str:
        key = self._api_key or os.environ.get("TWELVEDATA_API_KEY") or ""
        if not key:
            raise ProviderUnavailableError("TWELVEDATA_API_KEY is unset")
        return key

    def fetch(self, task: FetchTask) -> Batch:
        key = self._key()
        pts: list[Point] = []
        last_hash = ""
        for tgt in task.targets:
            pair = tgt.symbol.replace("=X", "")
            td_sym = f"{pair[:3]}/{pair[3:6]}" if "/" not in pair and len(pair) == 6 else pair
            self.limiter.wait()
            url = (
                TWELVEDATA_BASE
                + "?"
                + urlencode(
                    {
                        "symbol": td_sym,
                        "interval": "1day",
                        "start_date": task.start_date.isoformat(),
                        "end_date": (task.end_date + timedelta(days=1)).isoformat(),
                        "order": "ASC",
                        "outputsize": "5000",
                        "apikey": key,
                        "format": "JSON",
                    }
                )
            )
            raw = self._get_bytes(url, timeout=30.0, redact_secret=key)
            last_hash = sha256_bytes(raw)
            batch = parse_twelvedata_fx(
                json.loads(raw.decode("utf-8", "replace")),
                series_id=td_sym,
                start=task.start_date,
                end=task.end_date,
                payload_sha256=last_hash,
            )
            pts.extend(batch.points)
        return Batch(source=self.name, points=tuple(pts), payload_sha256=last_hash)


class TwelveDataEquitySource:
    """Instance-scoped Twelve Data daily equity/ETF PullSource (`eod_bars`)."""

    name = "twelvedata_equity"
    basis = "split_adjusted"
    granularity = "symbol_range"

    def __init__(
        self,
        *,
        api_key: str | None = None,
        limiter: RateLimiter | None = None,
        get_bytes=http_get_bytes,
    ) -> None:
        self._api_key = api_key
        self.limiter = limiter or RateLimiter(max_calls=8, window_seconds=60.0)
        self._get_bytes = get_bytes

    def _key(self) -> str:
        key = self._api_key or os.environ.get("TWELVEDATA_API_KEY") or ""
        if not key:
            raise ProviderUnavailableError("TWELVEDATA_API_KEY is unset")
        return key

    def fetch(self, task: FetchTask) -> Batch:
        key = self._key()
        bars: list[Bar] = []
        last_hash = ""
        for tgt in task.targets:
            self.limiter.wait()
            params: dict[str, str] = {
                "symbol": tgt.symbol,
                "interval": "1day",
                "start_date": task.start_date.isoformat(),
                "end_date": (task.end_date + timedelta(days=1)).isoformat(),
                "order": "ASC",
                "outputsize": str(tgt.config.get("outputsize", 100)),
                "apikey": key,
                "format": "JSON",
            }
            country = tgt.config.get("country", "United States")
            if country:
                params["country"] = str(country)
            url = TWELVEDATA_BASE + "?" + urlencode(params)
            raw = self._get_bytes(url, timeout=30.0, redact_secret=key)
            last_hash = sha256_bytes(raw)
            batch = parse_twelvedata_bars(
                json.loads(raw.decode("utf-8", "replace")),
                instrument_id=tgt.instrument_id,
                start=task.start_date,
                end=task.end_date,
                payload_sha256=last_hash,
            )
            bars.extend(batch.bars)
        return Batch(source=self.name, bars=tuple(bars), payload_sha256=last_hash)


def parse_twelvedata_spot_metal(
    payload: dict,
    *,
    instrument_id: str,
    symbol: str,
    start: date,
    end: date,
    now: datetime | None = None,
    payload_sha256: str = "",
) -> Batch:
    """Extract validated 16:00-17:00 America/New_York weekday spot metal closes (`XAU/USD`, `XAG/USD`)."""
    norm_sym = symbol.strip().upper()
    expected = _SPOT_METAL_META.get(norm_sym)
    if expected is None:
        raise ValidationError(
            f"Unsupported Twelve Data spot metal: {symbol!r} (choose from {sorted(_SPOT_METAL_META)})"
        )
    if not isinstance(payload, dict) or payload.get("status") == "error" or "values" not in payload:
        code = payload.get("code") if isinstance(payload, dict) else None
        if code == 429:
            raise ProviderRateLimitError("Twelve Data spot metal rate limit exceeded")
        raise ProviderSchemaError(f"Twelve Data spot metal invalid payload (code={code})")
    meta = payload.get("meta") or {}
    if not isinstance(meta, dict) or any(meta.get(k) != v for k, v in expected.items()):
        raise ProviderSchemaError(f"Twelve Data spot metal identity, units, or interval mismatch for {norm_sym}")
    now_utc = now or datetime.now(UTC)
    if now_utc.tzinfo is None:
        raise ValidationError("Spot metal completion check requires an aware datetime")

    seen: dict[date, float] = {}
    for row in payload.get("values") or []:
        try:
            observed = datetime.strptime(str(row["datetime"]), "%Y-%m-%d %H:%M:%S")
        except (KeyError, TypeError, ValueError) as exc:
            raise ProviderSchemaError(f"Invalid Twelve Data timestamp: {row!r}") from exc
        if observed.time() != time(16, 0):
            continue
        d = observed.date()
        if not (start <= d <= end) or d.weekday() >= 5:
            continue
        if now_utc < datetime.combine(d, time(17, 5), _NY_TZ):
            continue
        val = float(row["close"])
        if not math.isfinite(val) or val <= 0:
            raise ProviderSchemaError(f"Invalid spot metal close for {norm_sym}: {row.get('close')!r}")
        if d in seen and seen[d] != val:
            raise ProviderSchemaError(f"Conflicting spot metal closes for {norm_sym} on {d.isoformat()}")
        seen[d] = val

    if not seen:
        raise ProviderNoDataError(
            f"Twelve Data returned no completed 17:00 NY sessions for {norm_sym} in {start}..{end}"
        )
    bars = tuple(
        Bar(
            instrument_id=instrument_id,
            trade_date=d,
            provider="twelvedata_spot",
            close=seen[d],
            volume=None,
            basis="unadjusted",
        )
        for d in sorted(seen)
    )
    return Batch(source="twelvedata_spot", bars=bars, payload_sha256=payload_sha256)


class TwelveDataSpotSource:
    """Keyed Twelve Data 17:00 America/New_York spot precious-metals PullSource (`XAU/USD`, `XAG/USD`)."""

    name = "twelvedata_spot"
    basis = "unadjusted"
    granularity = "symbol_range"

    def __init__(
        self,
        *,
        api_key: str | None = None,
        limiter: RateLimiter | None = None,
        chunk_days: int = 35,
        get_bytes=http_get_bytes,
    ) -> None:
        self._api_key = api_key
        self.limiter = limiter or RateLimiter(max_calls=8, window_seconds=60.0)
        self.chunk_days = chunk_days
        self._get_bytes = get_bytes

    def _key(self) -> str:
        key = self._api_key or os.environ.get("TWELVEDATA_API_KEY") or ""
        if not key:
            raise ProviderUnavailableError("TWELVEDATA_API_KEY is unset")
        return key

    def fetch(self, task: FetchTask) -> Batch:
        key = self._key()
        all_bars: list[Bar] = []
        last_hash = ""
        for tgt in task.targets:
            sym = tgt.symbol.strip().upper()
            if sym not in _SPOT_METAL_META:
                raise ValidationError(f"Unsupported Twelve Data spot metal: {sym!r}")
            chunk_start = task.start_date
            while chunk_start <= task.end_date:
                chunk_end = min(task.end_date, chunk_start + timedelta(days=self.chunk_days - 1))
                self.limiter.wait()
                url = (
                    TWELVEDATA_BASE
                    + "?"
                    + urlencode(
                        {
                            "symbol": sym,
                            "interval": "1h",
                            "timezone": "America/New_York",
                            "start_date": chunk_start.isoformat(),
                            "end_date": (chunk_end + timedelta(days=1)).isoformat(),
                            "outputsize": "1000",
                            "order": "ASC",
                            "apikey": key,
                            "format": "JSON",
                        }
                    )
                )
                raw = self._get_bytes(url, timeout=30.0, redact_secret=key)
                last_hash = sha256_bytes(raw)
                batch = parse_twelvedata_spot_metal(
                    json.loads(raw.decode("utf-8", "replace")),
                    instrument_id=tgt.instrument_id,
                    symbol=sym,
                    start=chunk_start,
                    end=chunk_end,
                    payload_sha256=last_hash,
                )
                all_bars.extend(batch.bars)
                chunk_start = chunk_end + timedelta(days=1)
        return Batch(source=self.name, bars=tuple(all_bars), payload_sha256=last_hash)
