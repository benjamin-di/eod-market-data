"""Optional Yahoo Finance PullSource (`eod-market-data[yfinance]`, basis='split_adjusted')."""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, timedelta
from fractions import Fraction

from ..calendars import SessionCalendar, WeekdaySessionCalendar
from ..models import Bar, Batch, CorporateAction, ProviderSchemaError, ProviderUnavailableError, ReplaceWindow
from .base import FetchTask


class YFinanceSource:
    """Optional yfinance OHLCV + splits + dividends PullSource (`[yfinance]`)."""

    name = "yfinance"
    basis = "split_adjusted"
    granularity = "symbol_range"

    def __init__(self, *, calendar: SessionCalendar | None = None, download_fn=None, now_fn=None) -> None:
        self.calendar = calendar or WeekdaySessionCalendar()
        self._download_fn = download_fn
        self._now_fn = now_fn or (lambda: datetime.now(UTC))

    def _download(self, symbol: str, start: date, end: date):
        if self._download_fn is not None:
            return self._download_fn(symbol, start, end)
        try:
            import yfinance as yf
        except ImportError as exc:
            raise ProviderUnavailableError(
                "yfinance is not installed; install with `pip install eod-market-data[yfinance]`"
            ) from exc
        return yf.download(
            symbol,
            start=start.isoformat(),
            end=(end + timedelta(days=1)).isoformat(),
            progress=False,
            auto_adjust=False,
            actions=True,
        )

    def _parse_frame(self, df, tgt, start: date, end: date, now_utc: datetime):
        import pandas as pd

        bars: list[Bar] = []
        actions: list[CorporateAction] = []
        splits: dict[date, Fraction] = {}
        divisor = float(tgt.config.get("quote_divisor", 1.0))
        # Yahoo reports dividends in major currency units even for GBX/GBp (.L) tickers;
        # only scale dividends when dividend_divisor is explicitly configured.
        raw_div_divisor = tgt.config.get("dividend_divisor")
        div_divisor = float(raw_div_divisor) if raw_div_divisor is not None else 1.0
        emit_dividends = divisor == 1.0 or raw_div_divisor is not None
        div_ccy = str(tgt.config.get("dividend_currency") or tgt.currency or "").strip().upper()

        if df is None or len(df) == 0:
            return bars, actions, splits
        if isinstance(df.columns, pd.MultiIndex):
            df = df.copy()
            df.columns = df.columns.get_level_values(0)

        for idx, row in df.iterrows():
            d = idx.date() if hasattr(idx, "date") else pd.to_datetime(idx).date()
            if not (start <= d <= end):
                continue
            if tgt.mic and (
                not self.calendar.is_session(tgt.mic, d)
                or now_utc < self.calendar.session_close_utc(tgt.mic, d) + timedelta(minutes=15)
            ):
                continue
            if d.weekday() >= 5:
                continue

            raw_c = row.get("Close")
            if raw_c is not None and pd.notna(raw_c) and math.isfinite(float(raw_c)) and float(raw_c) > 0:
                c = float(raw_c) / divisor
                o = (
                    float(row["Open"]) / divisor
                    if "Open" in row and pd.notna(row["Open"]) and float(row["Open"]) > 0
                    else None
                )
                h = (
                    float(row["High"]) / divisor
                    if "High" in row and pd.notna(row["High"]) and float(row["High"]) > 0
                    else None
                )
                lo = (
                    float(row["Low"]) / divisor
                    if "Low" in row and pd.notna(row["Low"]) and float(row["Low"]) > 0
                    else None
                )
                v = (
                    float(row["Volume"])
                    if "Volume" in row and pd.notna(row["Volume"]) and float(row["Volume"]) >= 0
                    else None
                )
                if h is not None and c > h:
                    h = c
                if lo is not None and c < lo:
                    lo = c
                bars.append(
                    Bar(
                        instrument_id=tgt.instrument_id,
                        trade_date=d,
                        provider=self.name,
                        open=o,
                        high=h,
                        low=lo,
                        close=c,
                        volume=v,
                        basis=self.basis,
                    )
                )

            raw_split = row.get("Stock Splits")
            ratio = float(raw_split) if pd.notna(raw_split) else 0.0
            if not math.isfinite(ratio) or ratio < 0:
                raise ProviderSchemaError(f"Invalid Yahoo split ratio for {tgt.symbol!r} on {d}")
            if ratio > 0:
                frac = Fraction(ratio).limit_denominator(1000)
                if splits.setdefault(d, frac) != frac:
                    raise ProviderSchemaError(f"Conflicting Yahoo split ratios for {tgt.symbol!r} on {d}")
                actions.append(
                    CorporateAction(
                        instrument_id=tgt.instrument_id,
                        action_date=d,
                        kind="split",
                        provider=self.name,
                        ratio_num=frac.numerator,
                        ratio_den=frac.denominator,
                        unit_basis="split_adjusted",
                    )
                )

            if (
                emit_dividends
                and div_ccy
                and "Dividends" in row
                and pd.notna(row["Dividends"])
                and float(row["Dividends"]) > 0
            ):
                actions.append(
                    CorporateAction(
                        instrument_id=tgt.instrument_id,
                        action_date=d,
                        kind="dividend",
                        provider=self.name,
                        amount=float(row["Dividends"]) / div_divisor,
                        currency=div_ccy,
                        unit_basis="split_adjusted",
                    )
                )

        return bars, actions, splits

    def fetch(self, task: FetchTask) -> Batch:
        now_utc = self._now_fn()
        all_bars: list[Bar] = []
        all_actions: list[CorporateAction] = []
        replace_windows: list[ReplaceWindow] = []

        for tgt in task.targets:
            df = self._download(tgt.symbol, task.start_date, task.end_date)
            bars, actions, splits = self._parse_frame(df, tgt, task.start_date, task.end_date, now_utc)
            replace_start = task.start_date
            if splits:
                # Re-fetch full stored history from history_start so no pre-split bars remain stranded
                raw_hist_start = tgt.config.get("history_start")
                if raw_hist_start:
                    hist_start = (
                        date.fromisoformat(raw_hist_start) if isinstance(raw_hist_start, str) else raw_hist_start
                    )
                    if hist_start < task.start_date:
                        full_df = self._download(tgt.symbol, hist_start, task.end_date)
                        short_dates = {bar.trade_date for bar in bars}
                        bars, actions, full_splits = self._parse_frame(full_df, tgt, hist_start, task.end_date, now_utc)
                        if not splits.items() <= full_splits.items():
                            raise ProviderSchemaError(f"Yahoo refetch lost or changed a split for {tgt.symbol!r}")
                        missing = short_dates - {bar.trade_date for bar in bars}
                        if missing:
                            raise ProviderSchemaError(
                                f"Yahoo refetch dropped a close for {tgt.symbol!r} on {min(missing)}"
                            )
                        replace_start = hist_start
                if not bars:
                    raise ProviderSchemaError(
                        f"Yahoo split response for {tgt.symbol!r} ({replace_start}..{task.end_date}) "
                        "returned no valid closes"
                    )
                replace_windows.append(ReplaceWindow(tgt.instrument_id, self.name, replace_start, task.end_date))
            all_bars.extend(bars)
            all_actions.extend(actions)

        return Batch(
            source=self.name,
            bars=tuple(all_bars),
            actions=tuple(all_actions),
            replace_windows=tuple(replace_windows),
        )
