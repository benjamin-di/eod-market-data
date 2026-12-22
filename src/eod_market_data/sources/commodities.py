"""Official commodity sources: US EIA daily spot, SHFE/INE/ZCE futures, and World Bank Pink Sheet."""

from __future__ import annotations

import calendar
import io
import json
import math
import re
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections.abc import Sequence
from datetime import date, datetime, timedelta

from ..models import Bar, Batch, ProviderSchemaError, ValidationError
from .base import FetchTarget, FetchTask, RowAudit, http_get_bytes, no_rows_error, sha256_bytes

EIA_SPOT_URLS: dict[str, str] = {
    "RWTC": "https://www.eia.gov/dnav/pet/hist/LeafHandler.ashx?n=PET&s=RWTC&f=D",
    "WTI": "https://www.eia.gov/dnav/pet/hist/LeafHandler.ashx?n=PET&s=RWTC&f=D",
    "RBRTE": "https://www.eia.gov/dnav/pet/hist/LeafHandler.ashx?n=PET&s=RBRTE&f=D",
    "BRENT": "https://www.eia.gov/dnav/pet/hist/LeafHandler.ashx?n=PET&s=RBRTE&f=D",
    "RNGWHHD": "https://www.eia.gov/dnav/ng/hist/rngwhhdD.htm",
    "HENRY_HUB": "https://www.eia.gov/dnav/ng/hist/rngwhhdD.htm",
}

SHFE_URL = "https://www.shfe.com.cn/data/tradedata/future/dailydata/kx{ymd}.dat"
INE_URL = "https://www.ine.cn/data/tradedata/future/dailydata/kx{ymd}.dat"
ZCE_URL = "https://www.czce.com.cn/cn/DFSStaticFiles/Future/{year}/{ymd}/FutureDataDaily.txt"
WORLDBANK_LANDING_URL = "https://www.worldbank.org/en/research/commodity-markets"

_EIA_ROW_RE = re.compile(r"<tr[^>]*>\s*<td[^>]*class=['\"]B6['\"][^>]*>(.*?)</td>(.*?)</tr>", re.S)
_EIA_TD_RE = re.compile(r"<td[^>]*>(.*?)</td>", re.S)
_EIA_WEEK_RE = re.compile(r"(\d{4})\s+([A-Za-z]{3})-\s*(\d{1,2})\s+to\s+([A-Za-z]{3})-\s*(\d{1,2})")
_WB_LINK_RE = re.compile(
    r"https://" + re.escape("thedocs.worldbank.org/") + r"[^\"' <>]*CMO-Historical-Data-Monthly\.xlsx"
)
_XLSX_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}


def parse_eia_spot_html(
    html: str,
    instrument_id: str,
    *,
    start: date | None = None,
    end: date | None = None,
    payload_sha256: str = "",
) -> Batch:
    """Parse US EIA daily spot energy HTML table (WTI, Brent, Henry Hub) into `eod_bars`."""
    bars: list[Bar] = []
    audit = RowAudit()
    for raw_label, rest in _EIA_ROW_RE.findall(html):
        label = re.sub(r"&nbsp;|\s+", " ", re.sub(r"<[^>]+>", "", raw_label)).strip()
        m = _EIA_WEEK_RE.search(label)
        if not m:
            continue
        try:
            monday = datetime.strptime(f"{m.group(1)} {m.group(2)} {m.group(3)}", "%Y %b %d").date()
        except ValueError:
            continue
        cells = [re.sub(r"&nbsp;|<[^>]+>", "", td).strip() for td in _EIA_TD_RE.findall(rest)]
        for offset, cell in enumerate(cells[:5]):
            d = monday + timedelta(days=offset)
            # Checked first: WTI settled below zero in April 2020, which a bar cannot hold.
            if (start and d < start) or (end and d > end):
                audit.understood += 1
                continue
            val = audit.number("" if cell == "W" else cell, positive=True)
            if val is None:
                continue
            bars.append(
                Bar(
                    instrument_id=instrument_id,
                    trade_date=d,
                    provider="eia_spot",
                    close=val,
                    volume=None,
                    basis="unadjusted",
                )
            )
    if not bars:
        raise audit.empty_error(f"EIA spot HTML returned no observations for {instrument_id}")
    bars.sort(key=lambda b: b.trade_date)
    return Batch(source="eia_spot", bars=tuple(bars), payload_sha256=payload_sha256)


class EiaSpotSource:
    """Official US EIA daily spot energy PullSource (`WTI`/`RWTC`, `BRENT`/`RBRTE`, `HENRY_HUB`/`RNGWHHD`)."""

    name = "eia_spot"
    basis = "unadjusted"
    granularity = "symbol_range"

    def __init__(self, *, get_bytes=http_get_bytes) -> None:
        self._get_bytes = get_bytes

    def fetch(self, task: FetchTask) -> Batch:
        bars: list[Bar] = []
        last_hash = ""
        for tgt in task.targets:
            key = tgt.symbol.strip().upper()
            url = EIA_SPOT_URLS.get(key)
            if not url:
                raise ValidationError(f"Unsupported EIA spot symbol: {key!r} (choose from {sorted(EIA_SPOT_URLS)})")
            raw = self._get_bytes(url, timeout=25.0)
            last_hash = sha256_bytes(raw)
            batch = parse_eia_spot_html(
                raw.decode("utf-8", "replace"),
                tgt.instrument_id,
                start=task.start_date,
                end=task.end_date,
                payload_sha256=last_hash,
            )
            bars.extend(batch.bars)
        return Batch(source=self.name, bars=tuple(bars), payload_sha256=last_hash)


def _opt_pos(raw: object) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    s = str(raw).strip().replace(",", "")
    if not s or s == "-":
        return None
    val = float(s)
    return val if math.isfinite(val) and val > 0 else None


def parse_shfe_ine_json(
    payload: dict,
    targets: Sequence[FetchTarget],
    session: date,
    *,
    provider: str = "shfe",
    payload_sha256: str = "",
) -> Batch:
    """Parse SHFE / INE daily futures JSON (`kxYYYYMMDD.dat`) into `eod_bars` (settlement close)."""
    if not isinstance(payload, dict) or not isinstance(payload.get("o_curinstrument"), list):
        raise ProviderSchemaError(f"{provider.upper()} JSON missing o_curinstrument list")
    rep_date = str(payload.get("report_date") or "").strip()
    if rep_date and rep_date != session.strftime("%Y%m%d"):
        raise ProviderSchemaError(f"{provider.upper()} report_date {rep_date!r} != {session.strftime('%Y%m%d')!r}")

    by_contract: dict[str, dict] = {}
    for row in payload["o_curinstrument"]:
        if not isinstance(row, dict):
            continue
        prod = str(row.get("PRODUCTID") or "").strip().lower().replace("_f", "")
        month = str(row.get("DELIVERYMONTH") or "").strip()
        if not prod or not month.isdigit():
            continue
        by_contract[f"{prod}{month}".upper()] = row

    bars: list[Bar] = []
    for tgt in targets:
        contract = tgt.symbol.strip().upper()
        row = by_contract.get(contract)
        if row is None:
            raise ProviderSchemaError(f"{provider.upper()} missing contract {contract!r} on {session.isoformat()}")
        settle = _opt_pos(row.get("SETTLEMENTPRICE")) or _opt_pos(row.get("CLOSEPRICE"))
        if settle is None:
            raise ProviderSchemaError(f"{provider.upper()} invalid settlement price for {contract!r}")
        o = _opt_pos(row.get("OPENPRICE"))
        h = _opt_pos(row.get("HIGHESTPRICE"))
        lo = _opt_pos(row.get("LOWESTPRICE"))
        vol = _opt_pos(row.get("VOLUME"))
        bars.append(
            Bar(
                instrument_id=tgt.instrument_id,
                trade_date=session,
                provider=provider,
                open=o,
                high=max(h, settle) if h is not None else None,
                low=min(lo, settle) if lo is not None else None,
                close=settle,
                volume=vol,
                basis="unadjusted",
            )
        )
    return Batch(source=provider, bars=tuple(bars), payload_sha256=payload_sha256)


class ShfeIneFuturesSource:
    """Official Shanghai Futures Exchange (`shfe`) / INE (`ine`) bulk `venue_date` commodity futures PullSource."""

    basis = "unadjusted"
    granularity = "venue_date"

    def __init__(self, *, venue: str = "shfe", get_bytes=http_get_bytes) -> None:
        v = venue.strip().lower()
        if v not in {"shfe", "ine"}:
            raise ValidationError(f"Unsupported venue: {v!r} (expected 'shfe' or 'ine')")
        self.name = v
        self._get_bytes = get_bytes

    def fetch(self, task: FetchTask) -> Batch:
        session = task.start_date
        ymd = session.strftime("%Y%m%d")
        url = SHFE_URL.format(ymd=ymd) if self.name == "shfe" else INE_URL.format(ymd=ymd)
        raw = self._get_bytes(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"}, timeout=25.0)
        return parse_shfe_ine_json(
            json.loads(raw.decode("utf-8")),
            task.targets,
            session,
            provider=self.name,
            payload_sha256=sha256_bytes(raw),
        )


def parse_zce_daily_txt(
    text: str,
    targets: Sequence[FetchTarget],
    session: date,
    *,
    payload_sha256: str = "",
) -> Batch:
    """Parse Zhengzhou Commodity Exchange (`ZCE`) pipe-delimited daily futures TXT."""
    lines = [ln.strip() for ln in text.lstrip("\ufeff").splitlines() if ln.strip()]
    if not lines:
        raise ProviderSchemaError("ZCE daily TXT is empty")
    if session.isoformat() not in lines[0]:
        raise ProviderSchemaError(f"ZCE daily TXT header date mismatch for {session.isoformat()}: {lines[0][:80]!r}")

    by_contract: dict[str, list[str]] = {}
    for ln in lines[2:]:
        parts = [p.strip() for p in ln.split("|")]
        if len(parts) < 10:
            continue
        code = parts[0].upper()
        if code and code[0].isalpha():
            by_contract[code] = parts

    bars: list[Bar] = []
    for tgt in targets:
        contract = tgt.symbol.strip().upper()
        parts = by_contract.get(contract)
        if parts is None:
            raise ProviderSchemaError(f"ZCE missing contract {contract!r} on {session.isoformat()}")
        # cols: 0=code, 1=prev_settle, 2=open, 3=high, 4=low, 5=close, 6=settle, 9=vol
        settle = _opt_pos(parts[6]) or _opt_pos(parts[5])
        if settle is None:
            raise ProviderSchemaError(f"ZCE invalid settlement price for {contract!r}")
        o = _opt_pos(parts[2])
        h = _opt_pos(parts[3])
        lo = _opt_pos(parts[4])
        vol = _opt_pos(parts[9])
        bars.append(
            Bar(
                instrument_id=tgt.instrument_id,
                trade_date=session,
                provider="zce",
                open=o,
                high=max(h, settle) if h is not None else None,
                low=min(lo, settle) if lo is not None else None,
                close=settle,
                volume=vol,
                basis="unadjusted",
            )
        )
    return Batch(source="zce", bars=tuple(bars), payload_sha256=payload_sha256)


class ZceFuturesSource:
    """Official Zhengzhou Commodity Exchange (`zce`) bulk `venue_date` commodity futures PullSource."""

    name = "zce"
    basis = "unadjusted"
    granularity = "venue_date"

    def __init__(self, *, get_bytes=http_get_bytes) -> None:
        self._get_bytes = get_bytes

    def fetch(self, task: FetchTask) -> Batch:
        session = task.start_date
        url = ZCE_URL.format(year=session.year, ymd=session.strftime("%Y%m%d"))
        raw = self._get_bytes(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=25.0)
        return parse_zce_daily_txt(
            raw.decode("utf-8", "replace"),
            task.targets,
            session,
            payload_sha256=sha256_bytes(raw),
        )


def _parse_safe_xml(data: bytes) -> ET.Element:
    head = data[:4096].upper()
    if b"<!DOCTYPE" in head or b"<!ENTITY" in head:
        raise ProviderSchemaError("Rejected XML containing DOCTYPE or ENTITY declaration")
    try:
        return ET.fromstring(data)  # noqa: S314
    except ET.ParseError as exc:
        raise ProviderSchemaError(f"Malformed XLSX XML: {exc}") from exc


def parse_worldbank_cmo_xlsx(
    xlsx_bytes: bytes,
    targets: Sequence[FetchTarget],
    *,
    start: date | None = None,
    end: date | None = None,
    max_xml_bytes: int = 16 * 1024 * 1024,
    payload_sha256: str = "",
) -> Batch:
    """Parse World Bank Pink Sheet `Monthly Prices` XLSX with column-letter-aware sparse cell mapping."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(xlsx_bytes))
    except zipfile.BadZipFile as exc:
        raise ProviderSchemaError(f"Invalid World Bank XLSX: {exc}") from exc

    with zf:

        def _read_member(name: str) -> bytes:
            info = zf.getinfo(name)
            if info.file_size > max_xml_bytes:
                raise ProviderSchemaError(f"World Bank XLSX member {name!r} exceeds size cap")
            try:
                with zf.open(info) as h:
                    data = h.read(max_xml_bytes + 1)
            except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError) as exc:
                raise ProviderSchemaError(f"Corrupt World Bank XLSX member {name!r}: {exc}") from exc
            if len(data) > max_xml_bytes:
                raise ProviderSchemaError(f"World Bank XLSX member {name!r} uncompressed payload exceeds cap")
            return data

        wb = _parse_safe_xml(_read_member("xl/workbook.xml"))
        sheet_idx = next(
            (
                i
                for i, s in enumerate(wb.findall(".//m:sheet", _XLSX_NS), 1)
                if (s.attrib.get("name") or "").strip().lower() == "monthly prices"
            ),
            None,
        )
        if sheet_idx is None:
            raise ProviderSchemaError("World Bank Pink Sheet missing 'Monthly Prices' sheet")

        shared: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            sst = _parse_safe_xml(_read_member("xl/sharedStrings.xml"))
            shared = [
                "".join(t.text or "" for t in si.findall(".//m:t", _XLSX_NS)) for si in sst.findall(".//m:si", _XLSX_NS)
            ]

        sh = _parse_safe_xml(_read_member(f"xl/worksheets/sheet{sheet_idx}.xml"))
        rows = sh.findall(".//m:row", _XLSX_NS)

    def _row_map(r_el: ET.Element) -> dict[str, str]:
        out: dict[str, str] = {}
        for c in r_el.findall("m:c", _XLSX_NS):
            col = "".join(ch for ch in c.attrib.get("r", "") if ch.isalpha())
            v = c.find("m:v", _XLSX_NS)
            if not col or v is None or v.text is None:
                continue
            out[col] = shared[int(v.text)] if c.attrib.get("t") == "s" else v.text
        return out

    # Locate header row containing "Crude oil, Brent"
    header_idx: int | None = None
    col_by_name: dict[str, str] = {}
    for idx, r_el in enumerate(rows[:15]):
        rm = _row_map(r_el)
        if any("crude oil, brent" in val.lower() for val in rm.values()):
            header_idx = idx
            col_by_name = {val.strip().lower(): col for col, val in rm.items() if val.strip()}
            break
    if header_idx is None:
        raise ProviderSchemaError("World Bank Pink Sheet missing commodity header row")

    wanted: list[tuple[FetchTarget, str]] = []
    for tgt in targets:
        sym_low = tgt.symbol.strip().lower()
        col = col_by_name.get(sym_low) or next((c for name, c in col_by_name.items() if sym_low in name), None)
        if col is None:
            raise ProviderSchemaError(f"World Bank Pink Sheet missing commodity column {tgt.symbol!r}")
        wanted.append((tgt, col))

    bars: list[Bar] = []
    saw_row = False
    for r_el in rows[header_idx + 1 :]:
        rm = _row_map(r_el)
        raw_m = (rm.get("A") or "").strip()
        if len(raw_m) != 7 or raw_m[4] != "M":
            continue
        try:
            yr, mo = int(raw_m[:4]), int(raw_m[5:7])
            d = date(yr, mo, calendar.monthrange(yr, mo)[1])
        except ValueError:
            continue
        saw_row = True
        if start and d < start:
            continue
        if end and d > end:
            continue
        for tgt, col in wanted:
            val = _opt_pos(rm.get(col))
            if val is not None:
                bars.append(
                    Bar(
                        instrument_id=tgt.instrument_id,
                        trade_date=d,
                        provider="worldbank_cmo",
                        close=val,
                        volume=None,
                        basis="unadjusted",
                    )
                )
    if not bars:
        raise no_rows_error("World Bank Pink Sheet returned no observations in requested range", recognized=saw_row)
    bars.sort(key=lambda b: (b.instrument_id, b.trade_date))
    return Batch(source="worldbank_cmo", bars=tuple(bars), payload_sha256=payload_sha256)


class WorldBankCommoditySource:
    """Official World Bank Pink Sheet monthly commodity benchmark PullSource (dynamic current-year link discovery)."""

    name = "worldbank_cmo"
    basis = "unadjusted"
    granularity = "symbol_batch"

    def __init__(self, *, xlsx_url: str | None = None, get_bytes=http_get_bytes) -> None:
        self._xlsx_url = xlsx_url
        self._get_bytes = get_bytes

    def _resolve_url(self) -> str:
        if self._xlsx_url:
            return self._xlsx_url
        page = self._get_bytes(WORLDBANK_LANDING_URL, headers={"User-Agent": "Mozilla/5.0"}, timeout=20.0).decode(
            "utf-8", "replace"
        )
        m = _WB_LINK_RE.search(page)
        if not m:
            raise ProviderSchemaError("Could not locate current CMO-Historical-Data-Monthly.xlsx link on World Bank")
        return m.group(0)

    def fetch(self, task: FetchTask) -> Batch:
        url = self._resolve_url()
        raw = self._get_bytes(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=30.0)
        return parse_worldbank_cmo_xlsx(
            raw,
            task.targets,
            start=task.start_date,
            end=task.end_date,
            payload_sha256=sha256_bytes(raw),
        )
