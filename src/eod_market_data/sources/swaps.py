"""Official swap & OIS rate sources: DTCC CFTC SDR swaps, CME Term SOFR, and BoE OIS/Gilt curves (stdlib only)."""

from __future__ import annotations

import csv
import io
import json
import math
import re
import statistics
import xml.etree.ElementTree as ET
import zipfile
import zlib
from datetime import date, timedelta

from ..models import Batch, Point, ProviderNoDataError, ProviderSchemaError, ValidationError
from .base import FetchTask, RowAudit, http_get_bytes, no_rows_error, sha256_bytes, unzip_single_text

DTCC_SDR_URL = (
    "https://pddata.dtcc.com/ppd/api/report/cumulative/cftc/CFTC_CUMULATIVE_RATES_{year}_{month:02d}_{day:02d}.zip"
)
CME_SOFR_URL = "https://www.cmegroup.com/services/sofr-strip-rates/"
BOE_YIELD_CURVE_ZIP_URL = (
    "https://www.bankofengland.co.uk/-/media/boe/files/statistics/yield-curves/latest-yield-curve-data.zip"
)

BOE_ARCHIVE_URL = "https://www.bankofengland.co.uk/-/media/boe/files/statistics/yield-curves/{name}.zip"
_BOE_ARCHIVE_YEARS_RE = re.compile(r"_(\d{4}) to (\d{4}|present)\.xlsx$")
_BOE_ARCHIVE_FIRST_YEAR = 2016  # earlier OIS workbooks use a different sheet layout
_CELL_COLUMN_RE = re.compile(r"[A-Z]{1,3}")
_BOE_MAX_XLSX_BYTES = 32 * 1024 * 1024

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

# mode -> (current-month workbook, sheet, curve id, archive zip stem)
BOE_CURVE_FILES: dict[str, tuple[str, str, str, str]] = {
    "ois": ("OIS daily data current month.xlsx", "4. spot curve", "BOE_OIS", "oisddata"),
    "nominal": ("GLC Nominal daily data current month.xlsx", "4. spot curve", "BOE_GILT_NOM", "glcnominalddata"),
    "real": ("GLC Real daily data current month.xlsx", "4. spot curve", "BOE_GILT_REAL", "glcrealddata"),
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
        raise no_rows_error(
            f"DTCC SDR CSV yielded no qualifying swap tenors on {session.isoformat()}", recognized=bool(buckets)
        )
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
    audit = RowAudit()
    for row in payload["resultsStrip"]:
        if not isinstance(row, dict) or not row.get("date"):
            continue
        try:
            d = date.fromisoformat(str(row["date"])[:10])
        except ValueError:
            continue
        if (start and d < start) or (end and d > end):
            audit.understood += 1
            continue
        rates = row.get("rates")
        fixings = rates.get("sofrRatesFixing") if isinstance(rates, dict) else None
        if not isinstance(fixings, list):
            audit.rejected += 1
            fixings = []
        for fix in fixings:
            term = fix.get("term") if isinstance(fix, dict) else None
            if not isinstance(term, str) or not term.strip() or "price" not in fix:
                audit.rejected += 1
                continue
            val = audit.number(fix["price"])
            if val is not None:
                points.append(Point(f"CME_SOFR:{term.strip().upper()}", d, "cme_sofr", "yield_pct", val / 100.0))
        for json_key, tenor in (("average30day", "AVG30D"), ("average90day", "AVG90D"), ("average180day", "AVG180D")):
            if json_key not in row:
                continue
            val = audit.number(row[json_key])
            if val is not None:
                points.append(Point(f"CME_SOFR:{tenor}", d, "cme_sofr", "yield_pct", val / 100.0))
    if not points:
        raise audit.empty_error("CME SOFR strip returned no observations in requested range")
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


def _zip_names(raw_zip: bytes) -> list[str]:
    try:
        with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
            return zf.namelist()
    except zipfile.BadZipFile as exc:
        raise ProviderSchemaError(f"Invalid BoE ZIP archive: {exc}") from exc


def _unzip_member(raw_zip: bytes, name: str) -> bytes:
    """Read one workbook from a BoE ZIP within the size cap."""
    if name not in _zip_names(raw_zip):
        raise ProviderSchemaError(f"BoE ZIP missing {name!r}")
    try:
        with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf, zf.open(name) as member:
            data = member.read(_BOE_MAX_XLSX_BYTES + 1)
    except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError) as exc:
        raise ProviderSchemaError(f"Corrupt BoE ZIP member {name!r}: {exc}") from exc
    if len(data) > _BOE_MAX_XLSX_BYTES:
        raise ProviderSchemaError(f"BoE XLSX {name!r} exceeds size cap")
    return data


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
                # Blank cells may be left out, so the reference ("C7") decides the column, not the order.
                ref = _CELL_COLUMN_RE.match(c_el.attrib.get("r", ""))
                if ref is not None:
                    column = 0
                    for letter in ref.group():
                        column = column * 26 + ord(letter) - 64
                    cells.extend([""] * (column - 1 - len(cells)))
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
    audit = RowAudit()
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
        if (start and d < start) or (end and d > end):
            audit.understood += 1
            continue
        for tenor, raw_v in zip(tenors, row[1:], strict=False):
            if not tenor:
                continue
            val = audit.number(raw_v)
            if val is not None:
                points.append(Point(f"{curve_id}:{tenor}", d, "boe_curves", "yield_pct", val / 100.0))
    if not points:
        raise audit.empty_error(f"BoE yield curve XLSX returned no observations for {curve_id}")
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

    def _workbook_points(
        self, raw_zip: bytes, name: str, start: date | None = None, end: date | None = None
    ) -> tuple[Point, ...]:
        """Parse one workbook; empty when it holds nothing for the window, an error when it is unreadable."""
        _fname, sheet, curve_id, _archive = BOE_CURVE_FILES[self.mode]
        try:
            return parse_boe_curve_xlsx(
                _unzip_member(raw_zip, name), sheet_name=sheet, curve_id=curve_id, start=start, end=end
            ).points
        except ProviderNoDataError:
            return ()

    def _archive_points(self, start: date, end: date) -> list[Point]:
        """Read the multi-year archive workbooks that overlap `[start, end]`; every year must have one."""
        url = BOE_ARCHIVE_URL.format(name=BOE_CURVE_FILES[self.mode][3])
        raw = self._get_bytes(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=60.0)
        missing = set(range(max(start.year, _BOE_ARCHIVE_FIRST_YEAR), end.year + 1))
        points: list[Point] = []
        for name in _zip_names(raw):
            m = _BOE_ARCHIVE_YEARS_RE.search(name)
            if m is None or int(m.group(1)) < _BOE_ARCHIVE_FIRST_YEAR:
                continue
            last_year = end.year if m.group(2) == "present" else int(m.group(2))
            covered = set(range(max(int(m.group(1)), start.year), min(last_year, end.year) + 1))
            if covered:
                missing -= covered
                points.extend(self._workbook_points(raw, name, start, end))
        if missing:
            raise ProviderSchemaError(f"BoE archive holds no workbook for {sorted(missing)}")
        return points

    def fetch(self, task: FetchTask) -> Batch:
        raw = self._get_bytes(BOE_YIELD_CURVE_ZIP_URL, headers={"User-Agent": "Mozilla/5.0"}, timeout=30.0)
        fname = BOE_CURVE_FILES[self.mode][0]
        # The "latest" workbook holds its whole month, so the archive only has to reach the month before.
        month = min((p.trade_date for p in self._workbook_points(raw, fname)), default=date.max).replace(day=1)
        wanted = self._workbook_points(raw, fname, task.start_date, task.end_date)
        if task.start_date < month:
            older = self._archive_points(task.start_date, min(task.end_date, month - timedelta(days=1)))
            wanted = (*older, *wanted)
        if not wanted:
            raise ProviderNoDataError(
                f"BoE has not published {task.start_date.isoformat()}..{task.end_date.isoformat()} yet"
            )
        return Batch(source=self.name, points=wanted, payload_sha256=sha256_bytes(raw))
