"""Official India UDiFF BhavCopy bulk source covering NSE Equities, BSE Equities, and NSE Futures (stdlib only)."""

from __future__ import annotations

import csv
import io
import math
from collections.abc import Sequence
from datetime import date

from ..models import Bar, Batch, ProviderSchemaError, ValidationError
from .base import FetchTarget, FetchTask, http_get_bytes, sha256_bytes, unzip_single_text

_REQUIRED_UDIFF_COLS = {"TradDt", "Sgmt", "Src", "TckrSymb", "OpnPric", "HghPric", "LwPric", "ClsPric", "TtlTradgVol"}
_REQUIRED_FO_COLS = {"FinInstrmTp", "XpryDt"}


def _udiff_num(raw: str | None, *, allow_zero: bool = False) -> float | None:
    if raw is None or not raw.strip():
        return None
    try:
        val = float(raw.strip())
    except ValueError as exc:
        raise ProviderSchemaError(f"Invalid India UDiFF number: {raw!r}") from exc
    if not math.isfinite(val) or (val < 0 if allow_zero else val <= 0):
        return None
    return val


def parse_india_udiff_csv(
    text: str,
    targets: Sequence[FetchTarget],
    session: date,
    *,
    provider: str = "nse_cm",
    segment: str = "CM",
    expected_src: str | None = None,
    payload_sha256: str = "",
) -> Batch:
    """Parse one SEBI UDiFF BhavCopy CSV into Bars for all requested equity or futures targets.

    - Strict ISIN matching: when `tgt.config["isin"]` is set, no ticker fallback is allowed.
    - Equity (`CM`) lookups prefer `SctySrs == "EQ"` over block-deal/alternate series (`BL`, `BE`).
    - Futures (`FO`) match `(TckrSymb, XpryDt)` with `FinInstrmTp in ("IDF", "STF")`.
    """
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    required = _REQUIRED_UDIFF_COLS | (_REQUIRED_FO_COLS if segment == "FO" else set())
    if not reader.fieldnames or not required.issubset(set(reader.fieldnames)):
        raise ProviderSchemaError(f"India UDiFF BhavCopy columns changed: {reader.fieldnames!r}")

    by_isin: dict[str, dict[str, str]] = {}
    by_sym: dict[str, dict[str, str]] = {}
    by_fut: dict[tuple[str, str], dict[str, str]] = {}
    session_iso = session.isoformat()
    src_expected = expected_src or ("BSE" if provider.startswith("bse") else "NSE")

    for row in reader:
        if (row.get("TradDt") or "").strip()[:10] != session_iso:
            continue
        row_src = (row.get("Src") or "").strip().upper()
        row_sgmt = (row.get("Sgmt") or "").strip().upper()
        if row_src and row_src != src_expected:
            continue
        if row_sgmt and row_sgmt != segment:
            continue
        sym = (row.get("TckrSymb") or "").strip().upper()
        if segment == "FO":
            ftype = (row.get("FinInstrmTp") or "").strip().upper()
            expiry = (row.get("XpryDt") or "").strip()[:10]
            if ftype in {"IDF", "STF"} and sym and expiry:
                by_fut[(sym, expiry)] = row
        else:
            isin = (row.get("ISIN") or "").strip().upper()
            series = (row.get("SctySrs") or "").strip().upper()
            if isin and (isin not in by_isin or series == "EQ"):
                by_isin[isin] = row
            if sym and (sym not in by_sym or series == "EQ"):
                by_sym[sym] = row

    bars: list[Bar] = []
    for tgt in targets:
        row: dict[str, str] | None = None
        if segment == "FO":
            expiry = str(tgt.config.get("expiry") or "").strip()[:10]
            row = by_fut.get((tgt.symbol.strip().upper(), expiry))
        else:
            isin = str(tgt.config.get("isin") or "").strip().upper()
            if isin:
                # Strict ISIN match: never silently fall back to ticker when ISIN is pinned
                row = by_isin.get(isin)
            else:
                row = by_sym.get(tgt.symbol.strip().upper())
        if row is None:
            raise ProviderSchemaError(f"India UDiFF ({provider}) missing target {tgt.symbol!r} on {session_iso}")

        close = _udiff_num(row.get("SttlmPric")) if segment == "FO" else None
        if close is None:
            close = _udiff_num(row.get("ClsPric"))
        if close is None:
            raise ProviderSchemaError(f"India UDiFF missing close price for {tgt.symbol!r}")
        open_v = _udiff_num(row.get("OpnPric"))
        high_v = _udiff_num(row.get("HghPric"))
        low_v = _udiff_num(row.get("LwPric"))
        if segment == "FO":
            if high_v is not None and close > high_v:
                high_v = close
            if low_v is not None and close < low_v:
                low_v = close
        elif (high_v is not None and close > high_v) or (low_v is not None and close < low_v):
            raise ProviderSchemaError(f"India UDiFF close {close} outside [{low_v}, {high_v}] for {tgt.symbol!r}")
        vol = _udiff_num(row.get("TtlTradgVol"), allow_zero=True)
        bars.append(
            Bar(
                instrument_id=tgt.instrument_id,
                trade_date=session,
                provider=provider,
                open=open_v,
                high=high_v,
                low=low_v,
                close=close,
                volume=vol,
                basis="unadjusted",
            )
        )
    return Batch(source=provider, bars=tuple(bars), payload_sha256=payload_sha256)


class IndiaUdiffSource:
    """Official NSE Equities, BSE Equities, and NSE F&O bulk `venue_date` PullSource."""

    basis = "unadjusted"
    granularity = "venue_date"

    def __init__(self, *, venue: str = "nse_cm", get_bytes=http_get_bytes) -> None:
        if venue not in {"nse_cm", "bse_cm", "nse_fo"}:
            raise ValidationError(f"Unsupported India UDiFF venue: {venue!r}")
        self.venue = venue
        self.name = venue
        self._get_bytes = get_bytes

    def fetch(self, task: FetchTask) -> Batch:
        session = task.start_date
        ymd = session.strftime("%Y%m%d")
        if self.venue == "nse_cm":
            url = f"https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_{ymd}_F_0000.csv.zip"
            raw = self._get_bytes(url, timeout=30.0)
            text = unzip_single_text(raw)
            seg = "CM"
        elif self.venue == "nse_fo":
            url = f"https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_{ymd}_F_0000.csv.zip"
            raw = self._get_bytes(url, timeout=30.0)
            text = unzip_single_text(raw)
            seg = "FO"
        else:
            url = f"https://www.bseindia.com/download/BhavCopy/Equity/BhavCopy_BSE_CM_0_0_0_{ymd}_F_0000.CSV"
            raw = self._get_bytes(url, timeout=30.0)
            text = raw.decode("utf-8-sig", "replace")
            seg = "CM"
        return parse_india_udiff_csv(
            text, task.targets, session, provider=self.name, segment=seg, payload_sha256=sha256_bytes(raw)
        )
