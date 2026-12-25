"""Official Astana International Exchange (AIX / AIXK) daily historical source (stdlib only)."""

from __future__ import annotations

import json
import math
import re
import urllib.parse
from datetime import date

from ..models import Bar, Batch, ProviderSchemaError, ValidationError
from .base import FetchTask, RowAudit, http_get_bytes, sha256_bytes

AIX_BASE = "https://data-feed.aix.kz/api"
_SAFE_CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,20}$")


def _opt_float(raw: object) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) else None


def parse_aix_historical(
    payload: list,
    *,
    instrument_id: str,
    start: date,
    end: date,
    payload_sha256: str = "",
) -> Batch:
    """Parse AIX `/symbol/historical-specific/` JSON list into unadjusted `Bar` records."""
    if not isinstance(payload, list):
        raise ProviderSchemaError("AIX historical payload must be a JSON list")

    dedup: dict[date, tuple[float, dict]] = {}
    audit = RowAudit()
    for row in payload:
        if not isinstance(row, dict):
            audit.rejected += 1
            continue
        raw_date = row.get("date")
        if not isinstance(raw_date, str) or len(raw_date) < 10:
            audit.rejected += 1
            continue
        try:
            d = date.fromisoformat(raw_date[:10])
        except ValueError:
            audit.rejected += 1
            continue
        if not (start <= d <= end):
            audit.understood += 1
            continue
        if "closingPrice" not in row and "close" not in row:
            audit.rejected += 1
            continue
        raw_close = row.get("closingPrice")
        if raw_close is None:
            raw_close = row.get("close")
        close = audit.number(raw_close, positive=True)
        if close is None:
            continue
        dedup[d] = (close, row)

    if not dedup:
        raise audit.empty_error(
            f"AIX historical returned no observations for {instrument_id} in {start}..{end}",
            nothing_sent=len(payload) == 0,
        )

    bars: list[Bar] = []
    for d, (close, row) in sorted(dedup.items()):
        open_v = _opt_float(row.get("open"))
        high_v = _opt_float(row.get("high"))
        low_v = _opt_float(row.get("low"))
        vol_v = _opt_float(row.get("volume"))
        bars.append(
            Bar(
                instrument_id=instrument_id,
                trade_date=d,
                provider="aix",
                basis="unadjusted",
                open=open_v if (open_v is not None and open_v > 0) else None,
                high=high_v if (high_v is not None and high_v > 0) else None,
                low=low_v if (low_v is not None and low_v > 0) else None,
                close=close,
                volume=vol_v if (vol_v is not None and vol_v >= 0) else None,
                is_final=True,
            )
        )
    return Batch(source="aix", bars=tuple(bars), payload_sha256=payload_sha256)


class AixSource:
    """Official Astana International Exchange (`data-feed.aix.kz`) PullSource."""

    name = "aix"
    basis = "unadjusted"
    granularity = "symbol_range"

    def __init__(self, *, get_bytes=http_get_bytes) -> None:
        self._get_bytes = get_bytes

    def fetch(self, task: FetchTask) -> Batch:
        bars: list[Bar] = []
        last_hash = ""
        for tgt in task.targets:
            code = tgt.symbol.strip()
            if not _SAFE_CODE_RE.fullmatch(code):
                raise ValidationError(f"Invalid AIX security code: {tgt.symbol!r}")
            flt = {
                "dateFrom": f"{task.start_date.isoformat()}T00:00:00.000Z",
                "dateTo": f"{task.end_date.isoformat()}T23:59:59.000Z",
                "secCode": code,
            }
            url = f"{AIX_BASE}/symbol/historical-specific/?filter=" + urllib.parse.quote(json.dumps(flt))
            raw = self._get_bytes(
                url,
                headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
                timeout=30.0,
            )
            last_hash = sha256_bytes(raw)
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ProviderSchemaError(f"Invalid AIX JSON for {code}") from exc
            batch = parse_aix_historical(
                payload,
                instrument_id=tgt.instrument_id,
                start=task.start_date,
                end=task.end_date,
                payload_sha256=last_hash,
            )
            bars.extend(batch.bars)
        return Batch(source=self.name, bars=tuple(bars), payload_sha256=last_hash)
