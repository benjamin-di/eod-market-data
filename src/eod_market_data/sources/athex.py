"""Official Athens Exchange (ATHEX / XATH) chart-api daily close source (stdlib only)."""

from __future__ import annotations

import json
import re
from datetime import date

from ..models import Bar, Batch, ProviderSchemaError, ValidationError
from .base import FetchTask, RowAudit, http_get_bytes, sha256_bytes

ATHEX_BASE = "https://athens.euronext.com"
_SAFE_SYMBOL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,20}$")


def parse_athex_chart_api(
    payload: list,
    *,
    instrument_id: str,
    start: date,
    end: date,
    payload_sha256: str = "",
) -> Batch:
    """Parse ATHEX `chart-api` `[[ISO-ts, price], ...]` ticks into daily closing `Bar` records."""
    if not isinstance(payload, list):
        raise ProviderSchemaError("ATHEX chart-api payload must be a JSON list")

    last_by_day: dict[date, float] = {}
    audit = RowAudit()
    for tick in payload:
        if not isinstance(tick, (list, tuple)) or len(tick) < 2:
            audit.rejected += 1
            continue
        raw_ts, raw_px = tick[0], tick[1]
        if not isinstance(raw_ts, str) or len(raw_ts) < 10:
            audit.rejected += 1
            continue
        try:
            d = date.fromisoformat(raw_ts[:10])
        except ValueError:
            audit.rejected += 1
            continue
        if not (start <= d <= end):
            audit.understood += 1
            continue
        px = audit.number(raw_px, positive=True)
        if px is None:
            continue
        # Ticks arrive chronologically; the day's final tick is the closing-auction print.
        last_by_day[d] = px

    if not last_by_day:
        raise audit.empty_error(
            f"ATHEX chart-api returned no observations for {instrument_id} in {start}..{end}",
            nothing_sent=len(payload) == 0,
        )

    bars = tuple(
        Bar(
            instrument_id=instrument_id,
            trade_date=d,
            provider="athex",
            basis="unadjusted",
            close=px,
            volume=None,
            is_final=True,
        )
        for d, px in sorted(last_by_day.items())
    )
    return Batch(source="athex", bars=bars, payload_sha256=payload_sha256)


class AthexSource:
    """Official Athens Exchange (`athens.euronext.com`) latest-session close PullSource."""

    name = "athex"
    basis = "unadjusted"
    granularity = "symbol_range"

    def __init__(self, *, get_bytes=http_get_bytes) -> None:
        self._get_bytes = get_bytes

    def fetch(self, task: FetchTask) -> Batch:
        bars: list[Bar] = []
        last_hash = ""
        for tgt in task.targets:
            sym = tgt.symbol.strip()
            if not _SAFE_SYMBOL_RE.fullmatch(sym):
                raise ValidationError(f"Invalid ATHEX symbol: {tgt.symbol!r}")
            url = f"{ATHEX_BASE}/en/market-data/instruments/stocks/{sym}/chart-api"
            raw = self._get_bytes(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=30.0)
            last_hash = sha256_bytes(raw)
            try:
                payload = json.loads(raw.decode("utf-8", "replace"))
            except json.JSONDecodeError as exc:
                raise ProviderSchemaError(f"Invalid ATHEX JSON for {sym}") from exc
            batch = parse_athex_chart_api(
                payload,
                instrument_id=tgt.instrument_id,
                start=task.start_date,
                end=task.end_date,
                payload_sha256=last_hash,
            )
            bars.extend(batch.bars)
        return Batch(source=self.name, bars=tuple(bars), payload_sha256=last_hash)
