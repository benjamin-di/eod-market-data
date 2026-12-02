"""Official Taiwan TWSE (equities bulk) and TAIFEX (futures bulk) sources (stdlib only, unadjusted)."""

from __future__ import annotations

import csv
import io
import math
from collections.abc import Sequence
from datetime import date
from urllib.parse import urlencode

from ..models import Bar, Batch, ProviderSchemaError
from .base import FetchTarget, FetchTask, http_get_bytes, sha256_bytes


def _tw_num(raw: str | None, *, allow_zero: bool = False) -> float | None:
    if raw is None:
        return None
    s = raw.strip().replace(",", "")
    if not s or s in {"-", "--", "---"}:
        return None
    try:
        val = float(s)
    except ValueError as exc:
        raise ProviderSchemaError(f"Invalid Taiwan numeric field: {raw!r}") from exc
    if not math.isfinite(val) or (val < 0 if allow_zero else val <= 0):
        return None
    return val


def _roc_to_date(raw: str) -> date:
    s = raw.strip()
    try:
        if len(s) == 7 and s.isdigit():
            return date(int(s[:3]) + 1911, int(s[3:5]), int(s[5:7]))
        if "/" in s:
            parts = s.split("/")
            y = int(parts[0])
            if y < 1911:
                y += 1911
            return date(y, int(parts[1]), int(parts[2]))
        return date.fromisoformat(s[:10])
    except (ValueError, IndexError) as exc:
        raise ProviderSchemaError(f"Invalid Taiwan date: {raw!r}") from exc


def parse_twse_day_all_csv(
    text: str,
    targets: Sequence[FetchTarget],
    session: date,
    *,
    payload_sha256: str = "",
) -> Batch:
    """Parse TWSE `STOCK_DAY_ALL` CSV into Bars with strict session-date verification."""
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    required = {"日期", "證券代號", "收盤價"}
    if not reader.fieldnames or not required.issubset(set(reader.fieldnames)):
        raise ProviderSchemaError(f"TWSE STOCK_DAY_ALL columns changed: {reader.fieldnames!r}")

    by_code: dict[str, dict[str, str]] = {}
    for row in reader:
        raw_d = (row.get("日期") or "").strip()
        if not raw_d:
            raise ProviderSchemaError("TWSE row missing 日期 session date")
        if _roc_to_date(raw_d) != session:
            continue
        code = (row.get("證券代號") or "").strip().upper()
        if code:
            by_code[code] = row

    bars: list[Bar] = []
    for tgt in targets:
        row = by_code.get(tgt.symbol.strip().upper())
        if row is None:
            raise ProviderSchemaError(f"TWSE missing stock code {tgt.symbol!r} on {session.isoformat()}")
        close = _tw_num(row.get("收盤價"))
        if close is None:
            raise ProviderSchemaError(f"TWSE invalid close for {tgt.symbol!r}")
        open_v = _tw_num(row.get("開盤價"))
        high_v = _tw_num(row.get("最高價"))
        low_v = _tw_num(row.get("最低價"))
        if (high_v is not None and close > high_v) or (low_v is not None and close < low_v):
            raise ProviderSchemaError(f"TWSE close {close} outside [{low_v}, {high_v}] for {tgt.symbol!r}")
        vol = _tw_num(row.get("成交股數"), allow_zero=True)
        bars.append(
            Bar(
                instrument_id=tgt.instrument_id,
                trade_date=session,
                provider="twse",
                open=open_v,
                high=high_v,
                low=low_v,
                close=close,
                volume=vol,
                basis="unadjusted",
            )
        )
    return Batch(source="twse", bars=tuple(bars), payload_sha256=payload_sha256)


def parse_taifex_futures_csv(
    text: str,
    targets: Sequence[FetchTarget],
    session: date,
    *,
    payload_sha256: str = "",
) -> Batch:
    """Parse TAIFEX daily futures CSV requiring regular session (`交易時段 == '一般'`)."""
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    required = {"交易日期", "契約", "到期月份(週別)", "交易時段"}
    if not reader.fieldnames or not required.issubset(set(reader.fieldnames)):
        raise ProviderSchemaError(f"TAIFEX CSV columns changed: {reader.fieldnames!r}")

    by_key: dict[tuple[str, str], dict[str, str]] = {}
    for row in reader:
        raw_d = (row.get("交易日期") or "").strip()
        if not raw_d or _roc_to_date(raw_d) != session:
            continue
        sess = (row.get("交易時段") or "").strip()
        if sess != "一般":
            continue
        contract = (row.get("契約") or "").strip().upper()
        expiry = (row.get("到期月份(週別)") or "").strip().upper()
        if contract and expiry:
            by_key[(contract, expiry)] = row

    bars: list[Bar] = []
    for tgt in targets:
        contract = tgt.symbol.strip().upper()
        expiry = str(tgt.config.get("expiry") or "").strip().upper()
        row = by_key.get((contract, expiry))
        if row is None:
            raise ProviderSchemaError(f"TAIFEX missing {contract} {expiry} on {session.isoformat()}")
        close = _tw_num(row.get("結算價")) or _tw_num(row.get("收盤價"))
        if close is None:
            raise ProviderSchemaError(f"TAIFEX missing close/settlement for {contract} {expiry}")
        open_v = _tw_num(row.get("開盤價"))
        high_v = _tw_num(row.get("最高價"))
        low_v = _tw_num(row.get("最低價"))
        vol = _tw_num(row.get("成交量"), allow_zero=True)
        bars.append(
            Bar(
                instrument_id=tgt.instrument_id,
                trade_date=session,
                provider="taifex",
                open=open_v,
                high=max(high_v, close) if high_v is not None else None,
                low=min(low_v, close) if low_v is not None else None,
                close=close,
                volume=vol,
                basis="unadjusted",
            )
        )
    return Batch(source="taifex", bars=tuple(bars), payload_sha256=payload_sha256)


class TwseSource:
    """Official TWSE Taiwan equities bulk `venue_date` PullSource."""

    name = "twse"
    basis = "unadjusted"
    granularity = "venue_date"

    def __init__(self, *, get_bytes=http_get_bytes) -> None:
        self._get_bytes = get_bytes

    def fetch(self, task: FetchTask) -> Batch:
        url = "https://www.twse.com.tw/rwd/en/afterTrading/STOCK_DAY_ALL?response=open_data"
        raw = self._get_bytes(url, timeout=25.0)
        return parse_twse_day_all_csv(
            raw.decode("utf-8-sig", "replace"), task.targets, task.start_date, payload_sha256=sha256_bytes(raw)
        )


class TaifexSource:
    """Official TAIFEX Taiwan futures bulk `venue_date` PullSource (supports TX, MTX, etc.)."""

    name = "taifex"
    basis = "unadjusted"
    granularity = "venue_date"

    def __init__(self, *, commodity_id: str | None = None, get_bytes=http_get_bytes) -> None:
        self.commodity_id = commodity_id.upper() if commodity_id else None
        self._get_bytes = get_bytes

    def fetch(self, task: FetchTask) -> Batch:
        d_str = task.start_date.strftime("%Y/%m/%d")
        by_commodity: dict[str, list[FetchTarget]] = {}
        for tgt in task.targets:
            comm = str(tgt.config.get("commodity_id") or self.commodity_id or tgt.symbol).strip().upper()
            by_commodity.setdefault(comm, []).append(tgt)
        all_bars: list[Bar] = []
        last_hash = ""
        for comm, tgts in sorted(by_commodity.items()):
            query = urlencode(
                {
                    "down_type": "1",
                    "queryStartDate": d_str,
                    "queryEndDate": d_str,
                    "commodity_id": comm,
                }
            )
            url = f"https://www.taifex.com.tw/cht/3/futDataDown?{query}"
            raw = self._get_bytes(url, timeout=25.0)
            last_hash = sha256_bytes(raw)
            batch = parse_taifex_futures_csv(
                raw.decode("cp950", "replace"), tgts, task.start_date, payload_sha256=last_hash
            )
            all_bars.extend(batch.bars)
        return Batch(source=self.name, bars=tuple(all_bars), payload_sha256=last_hash)
