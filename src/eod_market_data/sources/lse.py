"""Official LSE native session close source (stdlib only, unadjusted, close-only with volume=None)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal

from ..calendars import SessionCalendar, WeekdaySessionCalendar
from ..models import Bar, Batch, ProviderSchemaError, ValidationError
from .base import FetchTask, http_get_bytes, sha256_bytes

ENDPOINT = "https://api.londonstockexchange.com/api/gw/lse/instruments/alldata/"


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
        for tgt in task.targets:
            tidm = tgt.symbol.strip()
            if not tidm or not tidm.isalnum():
                raise ValidationError(f"Invalid LSE TIDM: {tidm!r}")
            raw = self._get_bytes(ENDPOINT + tidm, headers={"Accept": "application/json"}, timeout=15.0)
            last_hash = sha256_bytes(raw)
            batch = parse_lse_close(
                json.loads(raw.decode("utf-8")),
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
