"""Official HKEX Derivatives Daily Market Report bulk source (HSI, HSCEI, HSTECH futures; stdlib only)."""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import date, datetime

from ..models import Bar, Batch, ProviderSchemaError, ValidationError
from .base import FetchTarget, FetchTask, http_get_bytes, sha256_bytes

HKEX_FUTURES_PRODUCTS = frozenset({"hsif", "hhif", "htif"})

_REPORT_DATE_RE = re.compile(r"\b(\d{1,2}\s+[A-Z]{3}\s+\d{4})\b", re.IGNORECASE)
_CONTRACT_ROW_RE = re.compile(
    r"^\s*([A-Z]{3}-\d{2})\s+.*?\|\s*"
    r"([0-9,-]+)\s+([0-9,-]+)\s+([0-9,-]+)\s+([0-9,-]+)\s+([0-9,]+)\s+[+-]?[0-9,-]+\s*\|"
)


def _num_opt(raw: str) -> float | None:
    s = raw.strip().replace(",", "")
    if not s or s == "-":
        return None
    try:
        val = float(s)
    except ValueError as exc:
        raise ProviderSchemaError(f"Invalid HKEX futures number: {raw!r}") from exc
    return val if val > 0 else None


def parse_hkex_futures_report(
    text: str,
    targets: Sequence[FetchTarget],
    session: date,
    *,
    payload_sha256: str = "",
) -> Batch:
    """Parse HKEX Derivatives Daily Market Report HTML with strict report-date verification."""
    if "DAILY MARKET REPORT" not in text.upper():
        raise ProviderSchemaError("HKEX derivatives report header missing")
    date_matches = _REPORT_DATE_RE.findall(text[:2000])
    if not date_matches:
        raise ProviderSchemaError("HKEX derivatives report missing trading date stamp")
    try:
        # HKEX reports print "Prev. Trading Day" on the left and "Trading Day of the Exchange" on the right.
        report_date = datetime.strptime(date_matches[-1].upper(), "%d %b %Y").date()
    except ValueError as exc:
        raise ProviderSchemaError(f"Invalid HKEX derivatives report date: {date_matches[-1]!r}") from exc
    if report_date != session:
        raise ProviderSchemaError(f"HKEX derivatives report date {report_date} != requested {session}")

    by_month: dict[str, tuple[float | None, float | None, float | None, float | None, float]] = {}
    for line in text.splitlines():
        m = _CONTRACT_ROW_RE.match(line)
        if not m:
            continue
        month = m.group(1).upper()
        o = _num_opt(m.group(2))
        h = _num_opt(m.group(3))
        lo = _num_opt(m.group(4))
        vol_raw = m.group(5).strip().replace(",", "")
        vol = float(vol_raw) if vol_raw.isdigit() else None
        settle = _num_opt(m.group(6))
        if settle is not None:
            by_month[month] = (o, h, lo, vol, settle)

    bars: list[Bar] = []
    for tgt in targets:
        month = str(tgt.config.get("contract_month") or tgt.symbol).strip().upper()
        found = by_month.get(month)
        if found is None:
            raise ProviderSchemaError(f"HKEX futures report missing contract month {month!r} on {session.isoformat()}")
        o, h, lo, vol, settle = found
        bars.append(
            Bar(
                instrument_id=tgt.instrument_id,
                trade_date=session,
                provider="hkex_futures",
                open=o,
                high=max(h, settle) if h is not None else None,
                low=min(lo, settle) if lo is not None else None,
                close=settle,
                volume=vol,
                basis="unadjusted",
            )
        )
    return Batch(source="hkex_futures", bars=tuple(bars), payload_sha256=payload_sha256)


class HkexFuturesSource:
    """Official HKEX Derivatives (`XHKF`) Daily Market Report bulk `venue_date` PullSource."""

    name = "hkex_futures"
    basis = "unadjusted"
    granularity = "venue_date"

    def __init__(self, *, product: str = "hsif", get_bytes=http_get_bytes) -> None:
        prod = product.strip().lower()
        if prod not in HKEX_FUTURES_PRODUCTS:
            raise ValidationError(f"Unsupported HKEX futures product: {prod!r}")
        self.product = prod
        self._get_bytes = get_bytes

    def fetch(self, task: FetchTask) -> Batch:
        session = task.start_date
        by_prod: dict[str, list[FetchTarget]] = {}
        for tgt in task.targets:
            prod = str(tgt.config.get("product") or self.product).strip().lower()
            if prod not in HKEX_FUTURES_PRODUCTS:
                raise ValidationError(f"Unsupported HKEX futures product: {prod!r}")
            by_prod.setdefault(prod, []).append(tgt)
        all_bars: list[Bar] = []
        last_hash = ""
        for prod, tgts in sorted(by_prod.items()):
            url = f"https://www.hkex.com.hk/eng/stat/dmstat/dayrpt/{prod}{session:%y%m%d}.htm"
            raw = self._get_bytes(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "text/html"}, timeout=30.0)
            last_hash = sha256_bytes(raw)
            batch = parse_hkex_futures_report(raw.decode("latin-1", "replace"), tgts, session, payload_sha256=last_hash)
            all_bars.extend(batch.bars)
        return Batch(source=self.name, bars=tuple(all_bars), payload_sha256=last_hash)
