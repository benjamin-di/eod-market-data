"""Official sovereign & central-bank rates/FX: Japan MoF JGB, HKMA HIBOR/FX, Riksbank SWESTR, IMF SDR."""

from __future__ import annotations

import csv
import io
import json
import math
from datetime import date, datetime

from ..models import Batch, Point, ProviderNoDataError, ProviderSchemaError, ValidationError
from .base import FetchTask, RowAudit, http_get_bytes, no_rows_error, sha256_bytes

MOF_JGB_HISTORY_URL = "https://www.mof.go.jp/english/policy/jgbs/reference/interest_rate/historical/jgbcme_all.csv"
MOF_JGB_URL = "https://www.mof.go.jp/english/policy/jgbs/reference/interest_rate/jgbcme.csv"
HKMA_HIBOR_URL = (
    "https://api.hkma.gov.hk/public/market-data-and-statistics/monthly-statistical-bulletin/"
    "er-ir/hk-interbank-ir-daily?segment=hibor.fixing&pagesize=100"
)
HKMA_FX_URL = (
    "https://api.hkma.gov.hk/public/market-data-and-statistics/monthly-statistical-bulletin/"
    "er-ir/er-eeri-daily?pagesize=100"
)
RIKSBANK_SWESTR_URL = "https://api.riksbank.se/swestr/v1/all/SWESTR?fromDate={start}"
IMF_SDR_TSV_URL = "https://www.imf.org/external/np/fin/data/rms_five.aspx?tsvflag=Y"

HKMA_HIBOR_FIELDS: dict[str, str] = {
    "ir_overnight": "ON",
    "ir_1w": "1W",
    "ir_1m": "1M",
    "ir_3m": "3M",
    "ir_6m": "6M",
    "ir_9m": "9M",
    "ir_12m": "12M",
}

IMF_CURRENCY_CODES: dict[str, str] = {
    "U.S. dollar": "USD",
    "Euro": "EUR",
    "Chinese yuan": "CNY",
    "Japanese yen": "JPY",
    "U.K. pound": "GBP",
    "Algerian dinar": "DZD",
    "Australian dollar": "AUD",
    "Botswana pula": "BWP",
    "Brazilian real": "BRL",
    "Brunei dollar": "BND",
    "Canadian dollar": "CAD",
    "Chilean peso": "CLP",
    "Colombian peso": "COP",
    "Czech koruna": "CZK",
    "Danish krone": "DKK",
    "Hungarian forint": "HUF",
    "Icelandic krona": "ISK",
    "Indian rupee": "INR",
    "Indonesian rupiah": "IDR",
    "Iranian rial": "IRR",
    "Israeli New Shekel": "ILS",
    "Kazakhstani tenge": "KZT",
    "Korean won": "KRW",
    "Kuwaiti dinar": "KWD",
    "Libyan dinar": "LYD",
    "Malaysian ringgit": "MYR",
    "Mauritian rupee": "MUR",
    "Mexican peso": "MXN",
    "Nepalese rupee": "NPR",
    "New Zealand dollar": "NZD",
    "Norwegian krone": "NOK",
    "Omani rial": "OMR",
    "Pakistani rupee": "PKR",
    "Peruvian sol": "PEN",
    "Philippine peso": "PHP",
    "Polish zloty": "PLN",
    "Qatari riyal": "QAR",
    "Russian ruble": "RUB",
    "Saudi Arabian riyal": "SAR",
    "Singapore dollar": "SGD",
    "South African rand": "ZAR",
    "Sri Lankan rupee": "LKR",
    "Swedish krona": "SEK",
    "Swiss franc": "CHF",
    "Thai baht": "THB",
    "Trinidadian dollar": "TTD",
    "Tunisian dinar": "TND",
    "U.A.E. dirham": "AED",
    "Uruguayan peso": "UYU",
}


def parse_mof_jgb_csv(
    text: str,
    *,
    curve_id: str = "JGB",
    start: date | None = None,
    end: date | None = None,
    payload_sha256: str = "",
) -> Batch:
    """Parse Japan Ministry of Finance daily JGB yield curve CSV (1Y–40Y)."""
    lines = [ln for ln in text.lstrip("\ufeff").splitlines() if ln.strip()]
    header_idx = next((i for i, ln in enumerate(lines) if ln.startswith("Date,")), None)
    if header_idx is None:
        raise ProviderSchemaError("MoF JGB CSV missing Date header row")
    reader = csv.DictReader(io.StringIO("\n".join(lines[header_idx:])))
    tenors = [c for c in (reader.fieldnames or []) if c and c != "Date"]
    points: list[Point] = []
    audit = RowAudit()
    for row in reader:
        raw_d = (row.get("Date") or "").strip()
        if not raw_d:
            continue
        try:
            parts = raw_d.split("/")
            d = date(int(parts[0]), int(parts[1]), int(parts[2]))
        except (ValueError, IndexError):
            continue
        if (start and d < start) or (end and d > end):
            audit.understood += 1
            continue
        for tenor in tenors:
            val = audit.number(row.get(tenor))
            if val is not None:
                points.append(Point(f"{curve_id}:{tenor.strip()}", d, "mof_jgb", "yield_pct", val / 100.0))
    if not points:
        raise audit.empty_error("MoF JGB CSV returned no observations in requested range")
    return Batch(source="mof_jgb", points=tuple(points), payload_sha256=payload_sha256)


class MofJgbSource:
    """Official Japan Ministry of Finance JGB yield curve CSV PullSource."""

    name = "mof_jgb"
    basis = "unadjusted"
    granularity = "symbol_batch"

    def __init__(self, *, get_bytes=http_get_bytes) -> None:
        self._get_bytes = get_bytes

    def fetch(self, task: FetchTask) -> Batch:
        def load(url: str) -> str:
            raw = self._get_bytes(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=30.0)
            hashes.append(sha256_bytes(raw))
            return raw.decode("utf-8", "replace")

        def parse(text: str, start: date | None = None, end: date | None = None) -> tuple[Point, ...]:
            try:
                return parse_mof_jgb_csv(text, start=start, end=end).points
            except ProviderNoDataError:
                return ()

        hashes: list[str] = []
        current = load(MOF_JGB_URL)
        # The current file starts with this month; anything older is only in the history file.
        first = min((p.trade_date for p in parse(current)), default=date.max)
        wanted = parse(current, task.start_date, task.end_date)
        if task.start_date < first:
            older = parse(load(MOF_JGB_HISTORY_URL), task.start_date, task.end_date)
            wanted = (*(p for p in older if p.trade_date < first), *wanted)
        if not wanted:
            raise ProviderNoDataError(
                f"MoF has not published {task.start_date.isoformat()}..{task.end_date.isoformat()} yet"
            )
        return Batch(source=self.name, points=wanted, payload_sha256=hashes[0])


def parse_hkma_hibor(
    payload: dict,
    *,
    start: date | None = None,
    end: date | None = None,
    payload_sha256: str = "",
) -> Batch:
    """Parse HKMA official daily HIBOR fixing JSON into `HIBOR:{TENOR}` (`yield_pct`, decimal)."""
    records = (payload.get("result") or {}).get("records") if isinstance(payload, dict) else None
    if not isinstance(records, list):
        raise ProviderSchemaError("HKMA HIBOR response missing result.records")
    points: list[Point] = []
    saw_row = False
    for rec in records:
        if not isinstance(rec, dict) or not rec.get("end_of_day"):
            continue
        d = date.fromisoformat(str(rec["end_of_day"])[:10])
        saw_row = True
        if start and d < start:
            continue
        if end and d > end:
            continue
        for key, tenor in HKMA_HIBOR_FIELDS.items():
            raw_v = rec.get(key)
            if raw_v is None or isinstance(raw_v, bool):
                continue
            val = float(raw_v)
            if math.isfinite(val):
                points.append(Point(f"HIBOR:{tenor}", d, "hkma", "yield_pct", val / 100.0))
    if not points:
        raise no_rows_error("HKMA HIBOR returned no observations in requested range", recognized=saw_row)
    return Batch(source="hkma", points=tuple(points), payload_sha256=payload_sha256)


def parse_hkma_fx(
    payload: dict,
    *,
    currencies: set[str] | None = None,
    start: date | None = None,
    end: date | None = None,
    payload_sha256: str = "",
) -> Batch:
    """Parse HKMA official daily FX JSON into `{CCY}/HKD` (`fx_rate`)."""
    records = (payload.get("result") or {}).get("records") if isinstance(payload, dict) else None
    if not isinstance(records, list):
        raise ProviderSchemaError("HKMA FX response missing result.records")
    allowed = {c.strip().upper() for c in currencies} if currencies else None
    points: list[Point] = []
    saw_row = False
    for rec in records:
        if not isinstance(rec, dict) or not rec.get("end_of_day"):
            continue
        d = date.fromisoformat(str(rec["end_of_day"])[:10])
        saw_row = True
        if start and d < start:
            continue
        if end and d > end:
            continue
        for key, raw_v in rec.items():
            if len(key) != 3 or not key.isalpha() or raw_v is None or isinstance(raw_v, bool):
                continue
            ccy = key.upper()
            if allowed is not None and ccy not in allowed:
                continue
            val = float(raw_v)
            if math.isfinite(val) and val > 0:
                points.append(Point(f"{ccy}/HKD", d, "hkma", "fx_rate", val))
    if not points:
        raise no_rows_error("HKMA FX returned no observations in requested range", recognized=saw_row)
    return Batch(source="hkma", points=tuple(points), payload_sha256=payload_sha256)


class HkmaSource:
    """Official Hong Kong Monetary Authority HIBOR (`hibor`) and FX (`fx`) JSON PullSource."""

    name = "hkma"
    basis = "unadjusted"
    granularity = "symbol_batch"

    def __init__(self, *, mode: str = "hibor", get_bytes=http_get_bytes) -> None:
        if mode not in {"hibor", "fx"}:
            raise ValidationError(f"Unsupported HKMA mode: {mode!r} (expected 'hibor' or 'fx')")
        self.mode = mode
        self._get_bytes = get_bytes

    def fetch(self, task: FetchTask) -> Batch:
        url = HKMA_HIBOR_URL if self.mode == "hibor" else HKMA_FX_URL
        raw = self._get_bytes(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"}, timeout=20.0)
        h = sha256_bytes(raw)
        data = json.loads(raw.decode("utf-8"))
        if self.mode == "hibor":
            return parse_hkma_hibor(data, start=task.start_date, end=task.end_date, payload_sha256=h)
        raw_ccys = [t.symbol.split("/")[0].strip().upper() for t in task.targets if t.symbol.strip()]
        ccys = None if (not raw_ccys or any(c in {"*", "ALL"} for c in raw_ccys)) else set(raw_ccys)
        return parse_hkma_fx(data, currencies=ccys, start=task.start_date, end=task.end_date, payload_sha256=h)


def parse_riksbank_swestr(
    payload: list,
    *,
    start: date | None = None,
    end: date | None = None,
    payload_sha256: str = "",
) -> Batch:
    """Parse Sveriges Riksbank SWESTR official JSON list into `RIKSBANK:SWESTR` (`yield_pct`)."""
    if not isinstance(payload, list):
        raise ProviderSchemaError("Riksbank SWESTR response is not a list")
    points: list[Point] = []
    saw_row = False
    for rec in payload:
        if not isinstance(rec, dict) or not rec.get("date") or rec.get("rate") is None:
            continue
        d = date.fromisoformat(str(rec["date"])[:10])
        saw_row = True
        if start and d < start:
            continue
        if end and d > end:
            continue
        val = float(rec["rate"])
        if math.isfinite(val):
            points.append(Point("RIKSBANK:SWESTR", d, "swestr", "yield_pct", val / 100.0))
    if not points:
        raise no_rows_error("Riksbank SWESTR returned no observations in requested range", recognized=saw_row)
    return Batch(source="swestr", points=tuple(points), payload_sha256=payload_sha256)


class RiksbankSwestrSource:
    """Official Sveriges Riksbank SWESTR overnight rate JSON PullSource."""

    name = "swestr"
    basis = "unadjusted"
    granularity = "symbol_batch"

    def __init__(self, *, get_bytes=http_get_bytes) -> None:
        self._get_bytes = get_bytes

    def fetch(self, task: FetchTask) -> Batch:
        url = RIKSBANK_SWESTR_URL.format(start=task.start_date.isoformat())
        raw = self._get_bytes(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"}, timeout=20.0)
        return parse_riksbank_swestr(
            json.loads(raw.decode("utf-8")),
            start=task.start_date,
            end=task.end_date,
            payload_sha256=sha256_bytes(raw),
        )


def parse_imf_sdr_tsv(
    text: str,
    *,
    currencies: set[str] | None = None,
    start: date | None = None,
    end: date | None = None,
    payload_sha256: str = "",
) -> Batch:
    """Parse IMF 5-day SDR TSV (`SDRs per Currency unit`) into `{CCY}/XDR` (`fx_rate`)."""
    lines = text.splitlines()
    header_idx = next((i for i, ln in enumerate(lines) if ln.startswith("Currency\t")), None)
    if header_idx is None:
        raise ProviderSchemaError("IMF SDR TSV missing Currency header")
    hdr_cols = lines[header_idx].split("\t")
    col_dates: list[date | None] = []
    for raw_d in hdr_cols[1:]:
        raw_d = raw_d.strip()
        try:
            col_dates.append(datetime.strptime(raw_d, "%B %d, %Y").date())
        except ValueError:
            col_dates.append(None)

    imf_codes_lower = {k.lower(): v for k, v in IMF_CURRENCY_CODES.items()}
    allowed = {c.strip().upper() for c in currencies} if currencies else None
    points: list[Point] = []
    audit = RowAudit()
    for ln in lines[header_idx + 1 :]:
        if not ln.strip():
            break  # stop before second section ("Currency units per SDR")
        parts = ln.split("\t")
        code = imf_codes_lower.get(parts[0].strip().lower())
        if not code or (allowed is not None and code not in allowed):
            continue
        for d, raw_v in zip(col_dates, parts[1:], strict=False):
            if d is None:
                continue
            if (start and d < start) or (end and d > end):
                audit.understood += 1
                continue
            val = audit.number(raw_v, positive=True)
            if val is not None:
                points.append(Point(f"{code}/XDR", d, "imf_fx", "fx_rate", val))
    if not points:
        raise audit.empty_error("IMF SDR TSV returned no observations in requested range")
    return Batch(source="imf_fx", points=tuple(points), payload_sha256=payload_sha256)


class ImfFxSource:
    """Official IMF SDR & multi-currency daily FX TSV PullSource."""

    name = "imf_fx"
    basis = "unadjusted"
    granularity = "symbol_batch"

    def __init__(self, *, get_bytes=http_get_bytes) -> None:
        self._get_bytes = get_bytes

    def fetch(self, task: FetchTask) -> Batch:
        raw = self._get_bytes(
            IMF_SDR_TSV_URL,
            headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36", "Accept": "*/*"},
            timeout=20.0,
        )
        raw_ccys = [t.symbol.split("/")[0].strip().upper() for t in task.targets if t.symbol.strip()]
        ccys = None if (not raw_ccys or any(c in {"*", "ALL"} for c in raw_ccys)) else set(raw_ccys)
        return parse_imf_sdr_tsv(
            raw.decode("utf-8", "replace"),
            currencies=ccys,
            start=task.start_date,
            end=task.end_date,
            payload_sha256=sha256_bytes(raw),
        )
