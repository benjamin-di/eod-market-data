"""Official B3 Brazil COTAHIST bulk `venue_date` fixed-width ZIP source (stdlib only, unadjusted)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date

from ..models import Bar, Batch, ProviderSchemaError
from .base import FetchTarget, FetchTask, http_get_bytes, sha256_bytes, unzip_single_text


def parse_b3_cotahist(
    text: str,
    targets: Sequence[FetchTarget],
    session: date,
    *,
    payload_sha256: str = "",
) -> Batch:
    """Parse B3 COTAHIST fixed-width text into Bars with FATCOT quotation-factor normalization."""
    ymd = session.strftime("%Y%m%d")
    by_ticker: dict[str, str] = {}
    by_isin: dict[str, str] = {}

    for line in text.splitlines():
        if len(line) < 170 or line[:2] != "01":
            continue
        if line[2:10] != ymd:
            continue
        tpmerc = line[24:27].strip()
        if tpmerc not in {"010", "020"}:  # 010=spot, 020=fractional
            continue
        ticker = line[12:24].strip().upper()
        if ticker and (ticker not in by_ticker or tpmerc == "010"):
            by_ticker[ticker] = line
        if len(line) >= 242:
            isin = line[230:242].strip().upper()
            if isin and tpmerc == "010":
                by_isin[isin] = line

    bars: list[Bar] = []
    for tgt in targets:
        isin = str(tgt.config.get("isin") or "").strip().upper()
        # Strict ISIN match when ISIN is configured: never silently fall back to ticker
        line = by_isin.get(isin) if isin else by_ticker.get(tgt.symbol.strip().upper())
        if line is None:
            raise ProviderSchemaError(f"B3 COTAHIST missing target {tgt.symbol!r} on {session.isoformat()}")

        try:
            fatcot = int(line[210:217]) if len(line) >= 217 and line[210:217].strip() else 1
            if fatcot <= 0:
                raise ValueError(f"invalid FATCOT {fatcot}")
            scale = 100.0 * fatcot
            open_v = int(line[56:69]) / scale
            high_v = int(line[69:82]) / scale
            low_v = int(line[82:95]) / scale
            close_v = int(line[108:121]) / scale
            vol = float(int(line[152:170]))
        except ValueError as exc:
            raise ProviderSchemaError(f"Malformed B3 COTAHIST numeric fields for {tgt.symbol!r}: {exc}") from exc

        if close_v <= 0:
            raise ProviderSchemaError(f"B3 COTAHIST non-positive close for {tgt.symbol!r}")
        if (high_v > 0 and close_v > high_v) or (low_v > 0 and close_v < low_v):
            raise ProviderSchemaError(f"B3 COTAHIST close {close_v} outside [{low_v}, {high_v}] for {tgt.symbol!r}")
        bars.append(
            Bar(
                instrument_id=tgt.instrument_id,
                trade_date=session,
                provider="b3",
                open=open_v if open_v > 0 else None,
                high=high_v if high_v > 0 else None,
                low=low_v if low_v > 0 else None,
                close=close_v,
                volume=vol,
                basis="unadjusted",
            )
        )
    return Batch(source="b3", bars=tuple(bars), payload_sha256=payload_sha256)


class B3CotahistSource:
    """Official B3 Brazil COTAHIST daily bulk `venue_date` PullSource."""

    name = "b3"
    basis = "unadjusted"
    granularity = "venue_date"

    def __init__(self, *, get_bytes=http_get_bytes) -> None:
        self._get_bytes = get_bytes

    def fetch(self, task: FetchTask) -> Batch:
        session = task.start_date
        dmy = session.strftime("%d%m%Y")
        url = f"https://bvmf.bmfbovespa.com.br/InstDados/SerHist/COTAHIST_D{dmy}.ZIP"
        raw = self._get_bytes(url, timeout=30.0)
        text = unzip_single_text(raw, encoding="latin-1")
        return parse_b3_cotahist(text, task.targets, session, payload_sha256=sha256_bytes(raw))
