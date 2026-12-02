"""Keyed Twelve Data FX & equity sources (instance-scoped rate limiter, stdlib only)."""

from __future__ import annotations

import json
import math
import os
from datetime import date, timedelta
from urllib.parse import urlencode

from ..models import Bar, Batch, Point, ProviderRateLimitError, ProviderSchemaError, ProviderUnavailableError
from .base import FetchTask, RateLimiter, http_get_bytes, sha256_bytes

TWELVEDATA_BASE = "https://api.twelvedata.com/time_series"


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
    points: list[Point] = []
    for bar in payload.get("values") or []:
        d = date.fromisoformat(str(bar["datetime"])[:10])
        if not (start <= d <= end):
            continue
        close = float(bar["close"])
        if math.isfinite(close) and close > 0:
            points.append(Point(series_id=series_id, trade_date=d, provider="twelvedata", field="fx_rate", value=close))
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
    bars: list[Bar] = []
    for row in payload.get("values") or []:
        d = date.fromisoformat(str(row["datetime"])[:10])
        if not (start <= d <= end):
            continue
        close = float(row["close"])
        open_val = float(row["open"]) if row.get("open") else None
        high = float(row["high"]) if row.get("high") else None
        low = float(row["low"]) if row.get("low") else None
        vol = float(row["volume"]) if row.get("volume") not in (None, "") else None
        bars.append(
            Bar(
                instrument_id=instrument_id,
                trade_date=d,
                provider="twelvedata",
                open=open_val,
                high=high,
                low=low,
                close=close,
                volume=vol,
                basis="split_adjusted",
            )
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
