"""Official LSE native session close source (stdlib only, unadjusted, close-only with volume=None)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal

from ..calendars import SessionCalendar, WeekdaySessionCalendar
from ..models import Bar, Batch, ProviderNoDataError, ProviderSchemaError, ValidationError
from .base import FetchTask, http_get_bytes, sha256_bytes

ENDPOINT = "https://apidata.londonstockexchange.com"


def _lse_decimal(raw: object, *, allow_zero: bool = False) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    s = str(raw).strip().replace(",", "")
    if not s or s == "-":
        return None
    val = Decimal(s)
    if not val.is_finite() or (val < 0 if allow_zero else val <= 0):
        raise ProviderSchemaError(f"Invalid LSE numeric value: {raw!r}")
    return val


def parse_lse_apidata(
    meta: dict,
    pricing: dict,
    instrument_id: str,
    *,
    tidm: str,
    isin: str,
    sedol: str,
    segment: str,
    quote_unit: str,
    session: date,
    calendar: SessionCalendar | None = None,
    now: datetime | None = None,
    payload_sha256: str = "",
) -> Batch:
    """Validate LSE `apidata` (`nrdp/v1` + `rdp/v1/pricing`) close and normalize GBX -> GBP."""
    if not isinstance(meta, dict) or not isinstance(pricing, dict):
        raise ProviderSchemaError("LSE apidata response is not a JSON object")
    expected = {
        "tidm": tidm,
        "isinCode": isin,
        "sedol": sedol,
        "segmentCode": segment,
        "currency": quote_unit,
        "mic": "XLON",
    }
    if any(str(meta.get(k, "")).strip() != v for k, v in expected.items()):
        raise ProviderSchemaError("LSE instrument identity, venue, or quote unit mismatch")
    if str(pricing.get("CURRENCY", "")).strip() != quote_unit:
        raise ProviderSchemaError("LSE pricing currency mismatch")

    cls_dt_raw = pricing.get("OFF_CLS_DT")
    if not isinstance(cls_dt_raw, str) or not cls_dt_raw.strip():
        raise ProviderSchemaError("LSE pricing missing OFF_CLS_DT")
    if cls_dt_raw.strip() == "-":  # blanked from the pre-market reset until the next official close
        raise ProviderNoDataError(f"LSE is not currently publishing an official close for {tidm}")
    try:
        cls_date = datetime.strptime(cls_dt_raw.strip(), "%d %B %Y").date()
    except ValueError as exc:
        raise ProviderSchemaError(f"Invalid LSE OFF_CLS_DT: {cls_dt_raw!r}") from exc

    now_utc = now or datetime.now(UTC)
    cal = calendar or WeekdaySessionCalendar()
    if cls_date != session or not cal.is_session("XLON", session) or now_utc < cal.session_close_utc("XLON", session):
        raise ProviderSchemaError("LSE close is not the requested completed XLON session")

    close_raw = _lse_decimal(pricing.get("OFF_CLOSE") or pricing.get("LAST_CLOSE"))
    if close_raw is None:
        raise ProviderSchemaError("Invalid LSE closing price")
    divisor = Decimal(100) if quote_unit.upper() == "GBX" else Decimal(1)
    open_raw = _lse_decimal(pricing.get("OPEN_PRC"))
    high_raw = _lse_decimal(pricing.get("HIGH_1"))
    low_raw = _lse_decimal(pricing.get("LOW_1"))
    vol_raw = _lse_decimal(pricing.get("ACVOL_1"), allow_zero=True)

    close_val = float(close_raw / divisor)
    high_val = float(high_raw / divisor) if high_raw is not None else None
    low_val = float(low_raw / divisor) if low_raw is not None else None
    bar = Bar(
        instrument_id=instrument_id,
        trade_date=session,
        provider="lse",
        open=float(open_raw / divisor) if open_raw is not None else None,
        high=max(high_val, close_val) if high_val is not None else None,
        low=min(low_val, close_val) if low_val is not None else None,
        close=close_val,
        volume=float(vol_raw) if vol_raw is not None else None,
        basis="unadjusted",
    )
    return Batch(source="lse", bars=(bar,), payload_sha256=payload_sha256)


def parse_lse_close(
    payload: dict,
    instrument_id: str,
    *,
    tidm: str,
    isin: str,
    sedol: str,
    segment: str,
    quote_unit: str,
    session: date,
    calendar: SessionCalendar | None = None,
    now: datetime | None = None,
    payload_sha256: str = "",
) -> Batch:
    """Validate LSE instrument identity, session close timestamp, and normalize GBX -> GBP."""
    if not isinstance(payload, dict):
        raise ProviderSchemaError("LSE response is not an instrument object")
    expected = {"tidm": tidm, "isin": isin, "sedol": sedol, "currency": quote_unit, "segment": segment}
    if (
        any(payload.get(k) != v for k, v in expected.items())
        or payload.get("islse") is not True
        or payload.get("ismidprice") is not False
        or not str(payload.get("csm", "")).endswith(".LSEUK")
    ):
        raise ProviderSchemaError("LSE instrument identity, venue, or quote unit mismatch")

    stamp_raw = payload.get("lastclosedate")
    if not isinstance(stamp_raw, str):
        raise ProviderSchemaError("LSE missing lastclosedate")
    stamp = datetime.fromisoformat(stamp_raw)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    stamp = stamp.astimezone(UTC)
    now_utc = now or datetime.now(UTC)
    cal = calendar or WeekdaySessionCalendar()
    if (
        stamp.date() != session
        or stamp > now_utc
        or not cal.is_session("XLON", session)
        or stamp < cal.session_close_utc("XLON", session)
    ):
        raise ProviderSchemaError("LSE close is not the requested completed XLON session")

    raw_close = payload.get("lastclose")
    if isinstance(raw_close, bool) or raw_close is None:
        raise ProviderSchemaError("Invalid LSE closing price")
    price = Decimal(str(raw_close))
    if not price.is_finite() or price <= 0:
        raise ProviderSchemaError("Invalid LSE closing price")

    divisor = Decimal(100) if quote_unit.upper() == "GBX" else Decimal(1)
    normalized_close = float(price / divisor)
    bar = Bar(
        instrument_id=instrument_id,
        trade_date=session,
        provider="lse",
        close=normalized_close,
        basis="unadjusted",
        volume=None,  # LSE alldata endpoint does not supply session volume
    )
    return Batch(source="lse", bars=(bar,), payload_sha256=payload_sha256)


class LseSource:
    """Official LSE latest-session close PullSource."""

    name = "lse"
    basis = "unadjusted"
    granularity = "symbol_range"

    def __init__(self, *, calendar: SessionCalendar | None = None, get_bytes=http_get_bytes) -> None:
        self.calendar = calendar or WeekdaySessionCalendar()
        self._get_bytes = get_bytes

    def fetch(self, task: FetchTask) -> Batch:
        bars: list[Bar] = []
        last_hash = ""
        headers = {"Accept": "application/json", "User-Agent": "Mozilla/5.0"}
        for tgt in task.targets:
            tidm = tgt.symbol.strip()
            if not tidm or not tidm.isalnum():
                raise ValidationError(f"Invalid LSE TIDM: {tidm!r}")
            meta_raw = self._get_bytes(f"{ENDPOINT}/nrdp/v1?tidm={tidm}", headers=headers, timeout=15.0)
            ric_raw = self._get_bytes(f"{ENDPOINT}/rdp/v1/ric?tidm={tidm}", headers=headers, timeout=15.0)
            ric_data = json.loads(ric_raw.decode("utf-8")).get("data") or {}
            ric = str(ric_data.get("ric") or "").strip()
            if not ric:
                raise ProviderSchemaError(f"LSE could not resolve RIC for {tidm!r}")
            pricing_raw = self._get_bytes(f"{ENDPOINT}/rdp/v1/pricing?ric={ric}", headers=headers, timeout=15.0)
            last_hash = sha256_bytes(pricing_raw)
            meta = json.loads(meta_raw.decode("utf-8")).get("data") or {}
            pricing = json.loads(pricing_raw.decode("utf-8")).get("data") or {}
            batch = parse_lse_apidata(
                meta,
                pricing,
                tgt.instrument_id,
                tidm=tidm,
                isin=str(tgt.config["isin"]),
                sedol=str(tgt.config["sedol"]),
                segment=str(tgt.config["segment"]),
                quote_unit=str(tgt.config.get("quote_unit", "GBP")),
                session=task.end_date,
                calendar=self.calendar,
                payload_sha256=last_hash,
            )
            bars.extend(batch.bars)
        return Batch(source=self.name, bars=tuple(bars), payload_sha256=last_hash)
