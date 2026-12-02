"""Official swap & OIS rate sources: DTCC CFTC SDR swaps, CME Term SOFR, and BoE OIS/Gilt curves (stdlib only)."""

from __future__ import annotations

import csv
import io
import json
import math
import statistics
import xml.etree.ElementTree as ET
import zipfile
import zlib
from datetime import date, timedelta

from ..models import Batch, Point, ProviderSchemaError, ValidationError
from .base import FetchTask, http_get_bytes, sha256_bytes, unzip_single_text

DTCC_SDR_URL = (
    "https://pddata.dtcc.com/ppd/api/report/cumulative/cftc/CFTC_CUMULATIVE_RATES_{year}_{month:02d}_{day:02d}.zip"
)
CME_SOFR_URL = "https://www.cmegroup.com/services/sofr-strip-rates/"
BOE_YIELD_CURVE_ZIP_URL = (
    "https://www.bankofengland.co.uk/-/media/boe/files/statistics/yield-curves/latest-yield-curve-data.zip"
)

SWAP_TENOR_YEARS: dict[int, str] = {
    1: "1Y",
    2: "2Y",
    3: "3Y",
    5: "5Y",
    7: "7Y",
    10: "10Y",
    15: "15Y",
    20: "20Y",
    30: "30Y",
}

BOE_CURVE_FILES: dict[str, tuple[str, str, str]] = {
    "ois": ("OIS daily data current month.xlsx", "4. spot curve", "BOE_OIS"),
    "nominal": ("GLC Nominal daily data current month.xlsx", "4. spot curve", "BOE_GILT_NOM"),
    "real": ("GLC Real daily data current month.xlsx", "4. spot curve", "BOE_GILT_REAL"),
}

_XLSX_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
_EXCEL_EPOCH = date(1899, 12, 30)


def parse_dtcc_sdr_rates_csv(
    text: str,
    session: date,
    *,
    currencies: set[str] | None = None,
    min_trades: int = 3,
    payload_sha256: str = "",
) -> Batch:
    """Derive daily spot-starting par IRS swap curves (median fixed rate) from CFTC/DTCC SDR cumulative CSV."""
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    required = {
        "Action type",
        "Event type",
        "Notional currency-Leg 1",
        "Notional currency-Leg 2",
        "Effective Date",
        "Expiration Date",
        "Fixed rate-Leg 1",
        "Fixed rate-Leg 2",
    }
    if not reader.fieldnames or not required.issubset(set(reader.fieldnames)):
        raise ProviderSchemaError("DTCC CFTC SDR CSV missing required swap columns")

    allowed_ccy = {c.strip().upper() for c in currencies} if currencies else None
    buckets: dict[tuple[str, str], list[float]] = {}
    for row in reader:
        if row.get("Action type") != "NEWT" or row.get("Event type") != "TRAD":
            continue
        if (row.get("Package indicator") or "").strip().lower() == "true":
            continue
        ccy1 = (row.get("Notional currency-Leg 1") or "").strip().upper()
        ccy2 = (row.get("Notional currency-Leg 2") or "").strip().upper()
        if not ccy1 or ccy1 != ccy2:
            continue
        if allowed_ccy is not None and ccy1 not in allowed_ccy:
            continue
        r1 = (row.get("Fixed rate-Leg 1") or "").strip()
        r2 = (row.get("Fixed rate-Leg 2") or "").strip()
        if bool(r1) == bool(r2):  # need exactly one fixed leg
            continue
        try:
            eff = date.fromisoformat((row.get("Effective Date") or "")[:10])
            exp = date.fromisoformat((row.get("Expiration Date") or "")[:10])
            rate = float(r1 or r2)
        except ValueError:
            continue
        if not math.isfinite(rate) or not (-0.05 < rate < 0.25):
            continue
        if not (-1 <= (eff - session).days <= 5):
            continue
        days = (exp - eff).days
        yrs = round(days / 365.25)
        tenor = SWAP_TENOR_YEARS.get(yrs)
        if tenor and abs(days - yrs * 365.25) <= 20:
            buckets.setdefault((ccy1, tenor), []).append(rate)

    points: list[Point] = []
    for (ccy, tenor), vals in sorted(buckets.items()):
        if len(vals) < min_trades:
            continue
        points.append(
            Point(
                series_id=f"SWAP_{ccy}:{tenor}",
                trade_date=session,
                provider="dtcc_sdr",
                field="yield_pct",
                value=round(statistics.median(vals), 6),
            )
        )
    if not points:
        raise ProviderSchemaError(f"DTCC SDR CSV yielded no qualifying swap tenors on {session.isoformat()}")
    return Batch(source="dtcc_sdr", points=tuple(points), payload_sha256=payload_sha256)


class DtccSdrSwapsSource:
    """Official CFTC/DTCC Swaps Data Repository daily par swap curve bulk `venue_date` PullSource."""

    name = "dtcc_sdr"
    basis = "unadjusted"
    granularity = "venue_date"

    def __init__(self, *, min_trades: int = 3, get_bytes=http_get_bytes) -> None:
        self.min_trades = min_trades
        self._get_bytes = get_bytes

    def fetch(self, task: FetchTask) -> Batch:
        session = task.start_date
        ccys = {t.symbol.strip().upper() for t in task.targets if len(t.symbol.strip()) == 3} or None
        url = DTCC_SDR_URL.format(year=session.year, month=session.month, day=session.day)
        raw = self._get_bytes(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=45.0)
        h = sha256_bytes(raw)
        csv_text = unzip_single_text(raw, max_bytes=128 * 1024 * 1024, encoding="utf-8-sig")
        return parse_dtcc_sdr_rates_csv(
            csv_text, session, currencies=ccys, min_trades=self.min_trades, payload_sha256=h
        )


def parse_cme_term_sofr(
    payload: dict,
    *,
    start: date | None = None,
    end: date | None = None,
    payload_sha256: str = "",
) -> Batch:
    """Parse CME official SOFR strip JSON (`1M`, `3M`, `6M`, `1Y` Term SOFR + 30/90/180d averages)."""
    if not isinstance(payload, dict) or not isinstance(payload.get("resultsStrip"), list):
        raise ProviderSchemaError("CME SOFR strip payload missing resultsStrip")
    points: list[Point] = []
    for row in payload["resultsStrip"]:
        if not isinstance(row, dict) or not row.get("date"):
            continue
        try:
            d = date.fromisoformat(str(row["date"])[:10])
        except ValueError:
            continue
        if start and d < start:
            continue
        if end and d > end:
            continue
        fixings = (row.get("rates") or {}).get("sofrRatesFixing") or []
        for fix in fixings:
            term = str(fix.get("term") or "").strip().upper()
            raw_p = str(fix.get("price") or "").strip()
            if not term or not raw_p or raw_p == "-":
                continue
            val = float(raw_p)
            if math.isfinite(val):
                points.append(Point(f"CME_SOFR:{term}", d, "cme_sofr", "yield_pct", val / 100.0))
        for json_key, tenor in (("average30day", "AVG30D"), ("average90day", "AVG90D"), ("average180day", "AVG180D")):
            raw_v = row.get(json_key)
            if raw_v is None or isinstance(raw_v, bool) or str(raw_v).strip() in {"", "-"}:
                continue
            val = float(raw_v)
            if math.isfinite(val):
                points.append(Point(f"CME_SOFR:{tenor}", d, "cme_sofr", "yield_pct", val / 100.0))
    if not points:
        raise ProviderSchemaError("CME SOFR strip returned no observations in requested range")
    return Batch(source="cme_sofr", points=tuple(points), payload_sha256=payload_sha256)


class CmeTermSofrSource:
    """Official CME Term SOFR (1M/3M/6M/1Y) + compounded SOFR averages JSON PullSource."""

    name = "cme_sofr"
    basis = "unadjusted"
    granularity = "symbol_batch"

    def __init__(self, *, get_bytes=http_get_bytes) -> None:
        self._get_bytes = get_bytes

    def fetch(self, task: FetchTask) -> Batch:
        raw = self._get_bytes(
            CME_SOFR_URL,
            headers={
                "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
                "Accept": "application/json,*/*",
            },
            timeout=20.0,
        )
        return parse_cme_term_sofr(
            json.loads(raw.decode("utf-8")),
            start=task.start_date,
            end=task.end_date,
            payload_sha256=sha256_bytes(raw),
        )


def _parse_safe_xml(data: bytes) -> ET.Element:
    """Parse bounded XML while rejecting DOCTYPE/ENTITY declarations (XXE/billion-laughs guard)."""
    head = data[:4096].upper()
    if b"<!DOCTYPE" in head or b"<!ENTITY" in head:
        raise ProviderSchemaError("Rejected XML containing DOCTYPE or ENTITY declaration")
    try:
        return ET.fromstring(data)  # noqa: S314
    except ET.ParseError as exc:
        raise ProviderSchemaError(f"Malformed XLSX XML: {exc}") from exc


def _read_xlsx_sheet_rows(
    xlsx_bytes: bytes,
    sheet_name: str,
    *,
    max_xml_bytes: int = 16 * 1024 * 1024,
) -> list[list[str]]:
    """Minimal stdlib-only XLSX worksheet reader (bounded XML decompression, zero third-party deps)."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(xlsx_bytes))
    except zipfile.BadZipFile as exc:
        raise ProviderSchemaError(f"Invalid XLSX archive: {exc}") from exc
    with zf:

        def _read_member(name: str) -> bytes:
            info = zf.getinfo(name)
            if info.file_size > max_xml_bytes:
                raise ProviderSchemaError(f"XLSX member {name!r} exceeds {max_xml_bytes} bytes")
            try:
                with zf.open(info) as h:
                    data = h.read(max_xml_bytes + 1)
            except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError) as exc:
                raise ProviderSchemaError(f"Corrupt XLSX member {name!r}: {exc}") from exc
            if len(data) > max_xml_bytes:
                raise ProviderSchemaError(f"XLSX member {name!r} uncompressed payload exceeds cap")
            return data

        wb = _parse_safe_xml(_read_member("xl/workbook.xml"))
        sheets = wb.findall(".//m:sheet", _XLSX_NS)
        sheet_idx: int | None = None
        for idx, sh in enumerate(sheets, 1):
            if (sh.attrib.get("name") or "").strip().lower() == sheet_name.strip().lower():
                sheet_idx = idx
                break
        if sheet_idx is None:
            raise ProviderSchemaError(f"XLSX missing sheet {sheet_name!r}")

        shared: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            sst = _parse_safe_xml(_read_member("xl/sharedStrings.xml"))
            shared = [
                "".join(t.text or "" for t in si.findall(".//m:t", _XLSX_NS)) for si in sst.findall(".//m:si", _XLSX_NS)
            ]

        sh_xml = _parse_safe_xml(_read_member(f"xl/worksheets/sheet{sheet_idx}.xml"))
        rows: list[list[str]] = []
        for row_el in sh_xml.findall(".//m:row", _XLSX_NS):
            cells: list[str] = []
            for c_el in row_el.findall("m:c", _XLSX_NS):
                v_el = c_el.find("m:v", _XLSX_NS)
                if v_el is None or v_el.text is None:
                    cells.append("")
                elif c_el.attrib.get("t") == "s":
                    cells.append(shared[int(v_el.text)])
                else:
                    cells.append(v_el.text)
            if any(cells):
                rows.append(cells)
        return rows


def parse_boe_curve_xlsx(
    xlsx_bytes: bytes,
    *,
    sheet_name: str = "4. spot curve",
    curve_id: str = "BOE_OIS",
    start: date | None = None,
    end: date | None = None,
    payload_sha256: str = "",
) -> Batch:
    """Parse Bank of England OIS/Gilt daily XLSX spot curve into `eod_points` (`yield_pct`, decimal)."""
    rows = _read_xlsx_sheet_rows(xlsx_bytes, sheet_name)
    tenors: list[str] = []
    data_start = 0
    for idx, row in enumerate(rows):
        if row and row[0].strip().lower().startswith("years"):
            for raw_y in row[1:]:
                if not raw_y.strip():
                    tenors.append("")
                    continue
                y = float(raw_y)
                if y == int(y):
                    tenors.append(f"{int(y)}Y")
                else:
                    tenors.append(f"{y:g}Y")
            data_start = idx + 1
            break
    if not tenors:
        raise ProviderSchemaError("BoE yield curve XLSX missing 'years:' header row")

    points: list[Point] = []
    for row in rows[data_start:]:
        if not row or not row[0].strip():
            continue
        try:
            serial = int(float(row[0].strip()))
        except ValueError:
            continue
        if serial < 30000:
            continue
        d = _EXCEL_EPOCH + timedelta(days=serial)
        if start and d < start:
            continue
        if end and d > end:
            continue
        for tenor, raw_v in zip(tenors, row[1:], strict=False):
            if not tenor or not raw_v.strip():
                continue
            try:
                val = float(raw_v.strip())
            except ValueError:
                continue
            if math.isfinite(val):
                points.append(Point(f"{curve_id}:{tenor}", d, "boe_curves", "yield_pct", val / 100.0))
    if not points:
        raise ProviderSchemaError(f"BoE yield curve XLSX returned no observations for {curve_id}")
    return Batch(source="boe_curves", points=tuple(points), payload_sha256=payload_sha256)


class BoeYieldCurveSource:
    """Official Bank of England GBP OIS (SONIA swap) & Gilt curve ZIP/XLSX PullSource (stdlib only)."""

    name = "boe_curves"
    basis = "unadjusted"
    granularity = "symbol_batch"

    def __init__(self, *, mode: str = "ois", get_bytes=http_get_bytes) -> None:
        if mode not in BOE_CURVE_FILES:
            raise ValidationError(f"Unsupported BoE curve mode: {mode!r} (choose from {sorted(BOE_CURVE_FILES)})")
        self.mode = mode
        self._get_bytes = get_bytes

    def fetch(self, task: FetchTask) -> Batch:
        fname, sheet, curve_id = BOE_CURVE_FILES[self.mode]
        raw_zip = self._get_bytes(BOE_YIELD_CURVE_ZIP_URL, headers={"User-Agent": "Mozilla/5.0"}, timeout=30.0)
        h = sha256_bytes(raw_zip)
        try:
            with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
                if fname not in zf.namelist():
                    raise ProviderSchemaError(f"BoE ZIP missing {fname!r}")
                info = zf.getinfo(fname)
                if info.file_size > 32 * 1024 * 1024:
                    raise ProviderSchemaError(f"BoE XLSX {fname!r} exceeds size cap")
                xlsx_bytes = zf.read(info)
        except zipfile.BadZipFile as exc:
            raise ProviderSchemaError(f"Invalid BoE ZIP archive: {exc}") from exc
        return parse_boe_curve_xlsx(
            xlsx_bytes,
            sheet_name=sheet,
            curve_id=curve_id,
            start=task.start_date,
            end=task.end_date,
            payload_sha256=h,
        )
