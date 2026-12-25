"""Keyed Alpha Vantage TIME_SERIES_DAILY source (instance-scoped rate limiter, stdlib only)."""

from __future__ import annotations

import json
import math
import os
from datetime import date
from urllib.parse import urlencode

from ..models import (
    Bar,
    Batch,
    ProviderRateLimitError,
    ProviderSchemaError,
    ProviderUnavailableError,
)
from .base import FetchTask, RateLimiter, RowAudit, http_get_bytes, sha256_bytes

ALPHAVANTAGE_BASE = "https://www.alphavantage.co/query"


def _opt_float(raw: object) -> float | None:
    if raw is None or raw == "":
        return None
    try:
        val = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) else None


def parse_alphavantage_daily(
    payload: dict,
    *,
    instrument_id: str,
    start: date,
    end: date,
    payload_sha256: str = "",
) -> Batch:
    """Parse Alpha Vantage `TIME_SERIES_DAILY` JSON into unadjusted `Bar` records."""
    if not isinstance(payload, dict):
        raise ProviderSchemaError("Alpha Vantage payload must be a JSON object")
    ts = payload.get("Time Series (Daily)")
    if not isinstance(ts, dict):
        if payload.get("Note") or payload.get("Information"):
            msg = str(payload.get("Note") or payload.get("Information"))[:120]
            raise ProviderRateLimitError(f"Alpha Vantage quota/rate limit: {msg}")
        msg = str(payload.get("Error Message") or "unexpected payload")[:120]
        raise ProviderSchemaError(f"Alpha Vantage invalid payload: {msg}")

    bars: list[Bar] = []
    audit = RowAudit()
    for ds, row in ts.items():
        if not isinstance(row, dict):
            audit.rejected += 1
            continue
        try:
            d = date.fromisoformat(str(ds)[:10])
        except ValueError:
            audit.rejected += 1
            continue
        if not (start <= d <= end):
            audit.understood += 1
            continue
        if "4. close" not in row:
            audit.rejected += 1
            continue
        close = audit.number(row.get("4. close"), positive=True)
        if close is None:
            continue
        open_v = _opt_float(row.get("1. open"))
        high_v = _opt_float(row.get("2. high"))
        low_v = _opt_float(row.get("3. low"))
        vol_v = _opt_float(row.get("5. volume"))
        bars.append(
            Bar(
                instrument_id=instrument_id,
                trade_date=d,
                provider="alphavantage",
                basis="unadjusted",
                open=open_v if (open_v is not None and open_v > 0) else None,
                high=high_v if (high_v is not None and high_v > 0) else None,
                low=low_v if (low_v is not None and low_v > 0) else None,
                close=close,
                volume=vol_v if (vol_v is not None and vol_v >= 0) else None,
                is_final=True,
            )
        )
    if not bars:
        raise audit.empty_error(
            f"Alpha Vantage returned no observations for {instrument_id} in {start}..{end}",
            nothing_sent=len(ts) == 0,
        )
    bars.sort(key=lambda b: b.trade_date)
    return Batch(source="alphavantage", bars=tuple(bars), payload_sha256=payload_sha256)


class AlphaVantageSource:
    """Instance-scoped Alpha Vantage `TIME_SERIES_DAILY` PullSource (unadjusted, free-tier compact)."""

    name = "alphavantage"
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
        self.limiter = limiter or RateLimiter(max_calls=5, window_seconds=60.0, min_interval=13.0)
        self._get_bytes = get_bytes

    def _key(self) -> str:
        key = self._api_key or os.environ.get("ALPHAVANTAGE_API_KEY") or ""
        if not key:
            raise ProviderUnavailableError("ALPHAVANTAGE_API_KEY is unset")
        return key

    def fetch(self, task: FetchTask) -> Batch:
        key = self._key()
        bars: list[Bar] = []
        last_hash = ""
        for tgt in task.targets:
            self.limiter.wait()
            url = (
                ALPHAVANTAGE_BASE
                + "?"
                + urlencode(
                    {
                        "function": "TIME_SERIES_DAILY",
                        "symbol": tgt.symbol,
                        "outputsize": str(tgt.config.get("outputsize", "compact")),
                        "datatype": "json",
                        "apikey": key,
                    }
                )
            )
            raw = self._get_bytes(url, timeout=30.0, redact_secret=key)
            last_hash = sha256_bytes(raw)
            batch = parse_alphavantage_daily(
                json.loads(raw.decode("utf-8", "replace")),
                instrument_id=tgt.instrument_id,
                start=task.start_date,
                end=task.end_date,
                payload_sha256=last_hash,
            )
            bars.extend(batch.bars)
        return Batch(source=self.name, bars=tuple(bars), payload_sha256=last_hash)
