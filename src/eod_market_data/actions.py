"""Exact rational split adjustment and dividend total-return math (stdlib only)."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Sequence
from datetime import date
from fractions import Fraction

from .models import BasisMismatchError, CorporateAction, ResolvedBar, ValidationError


def split_divisors(dates: Sequence[date], actions: Sequence[CorporateAction]) -> list[Fraction]:
    """Return exact cumulative future split divisors for arbitrary `dates`.

    Dividing an as-traded price on date `d` by the divisor expresses it in the
    latest share unit. Only `effective` split actions strictly after `d` apply.
    """
    splits_by_date: dict[date, Fraction] = {}
    for act in actions:
        if act.kind != "split" or act.status != "effective":
            continue
        assert act.ratio_num is not None and act.ratio_den is not None
        factor = Fraction(act.ratio_num, act.ratio_den)
        splits_by_date[act.action_date] = splits_by_date.get(act.action_date, Fraction(1, 1)) * factor

    if not splits_by_date:
        return [Fraction(1, 1) for _ in dates]

    sorted_split_dates = sorted(splits_by_date)
    suffix: list[Fraction] = [Fraction(1, 1)] * len(sorted_split_dates)
    running = Fraction(1, 1)
    for idx in range(len(sorted_split_dates) - 1, -1, -1):
        running *= splits_by_date[sorted_split_dates[idx]]
        suffix[idx] = running

    out: list[Fraction] = []
    n_splits = len(sorted_split_dates)
    for d in dates:
        pos = bisect_right(sorted_split_dates, d)
        out.append(suffix[pos] if pos < n_splits else Fraction(1, 1))
    return out


def adjust_bars(
    bars: Sequence[ResolvedBar],
    actions: Sequence[CorporateAction],
    *,
    adjustment: str = "split",
) -> list[ResolvedBar]:
    """Adjust an ascending sequence of single-instrument bars (`as_traded`, `split`, or `total_return`).

    Expects `actions` to be deduplicated per `(action_date, kind)` across providers.
    Refuses to silently stitch mixed `unadjusted` and `split_adjusted` rows or
    mix cross-currency dividends into total-return compounding.
    """
    if adjustment not in {"as_traded", "split", "total_return"}:
        raise ValidationError(f"Unsupported adjustment mode: {adjustment!r}")
    if not bars:
        return []

    bases = {b.basis for b in bars}
    if len(bases) > 1:
        raise BasisMismatchError(
            f"Cannot stitch mixed adjustment bases ({sorted(bases)}) for {bars[0].instrument_id} "
            "without explicit provider selection"
        )
    basis = next(iter(bases))

    if adjustment == "as_traded":
        if basis != "unadjusted":
            raise BasisMismatchError(
                f"Instrument {bars[0].instrument_id} only has {basis!r} bars; as_traded series unavailable"
            )
        return [
            ResolvedBar(
                instrument_id=b.instrument_id,
                trade_date=b.trade_date,
                provider=b.provider,
                basis=b.basis,
                currency=b.currency,
                price_unit=b.price_unit,
                open=b.open,
                high=b.high,
                low=b.low,
                close=b.close,
                volume=b.volume,
                is_final=b.is_final,
                adjustment_mode="as_traded",
            )
            for b in bars
        ]

    # Step 1: Split-adjusted series
    if basis == "split_adjusted":
        split_bars = [
            ResolvedBar(
                instrument_id=b.instrument_id,
                trade_date=b.trade_date,
                provider=b.provider,
                basis=b.basis,
                currency=b.currency,
                price_unit=b.price_unit,
                open=b.open,
                high=b.high,
                low=b.low,
                close=b.close,
                volume=b.volume,
                is_final=b.is_final,
                adjustment_mode="split",
            )
            for b in bars
        ]
    else:
        divs = split_divisors([b.trade_date for b in bars], actions)
        split_bars = []
        for b, div in zip(bars, divs, strict=True):
            f_div = float(div)
            split_bars.append(
                ResolvedBar(
                    instrument_id=b.instrument_id,
                    trade_date=b.trade_date,
                    provider=b.provider,
                    basis=b.basis,
                    currency=b.currency,
                    price_unit=b.price_unit,
                    open=(b.open / f_div) if b.open is not None else None,
                    high=(b.high / f_div) if b.high is not None else None,
                    low=(b.low / f_div) if b.low is not None else None,
                    close=b.close / f_div,
                    volume=(b.volume * f_div) if b.volume is not None else None,
                    is_final=b.is_final,
                    adjustment_mode="split",
                )
            )

    if adjustment == "split":
        return split_bars

    # Step 2: Total-return backward dividend compounding.
    div_events = [a for a in actions if a.kind == "dividend" and a.status == "effective" and a.amount]
    if not div_events:
        return [
            ResolvedBar(
                instrument_id=b.instrument_id,
                trade_date=b.trade_date,
                provider=b.provider,
                basis=b.basis,
                currency=b.currency,
                price_unit=b.price_unit,
                open=b.open,
                high=b.high,
                low=b.low,
                close=b.close,
                volume=b.volume,
                is_final=b.is_final,
                adjustment_mode="total_return",
            )
            for b in split_bars
        ]

    bar_ccy = split_bars[0].currency
    for act in div_events:
        if bar_ccy and act.currency and act.currency != bar_ccy:
            raise ValidationError(
                f"Dividend currency {act.currency!r} does not match bar currency {bar_ccy!r} "
                f"for {split_bars[0].instrument_id} on {act.action_date}"
            )

    # Express as-traded dividends in current split-adjusted units
    as_traded_divs = [a for a in div_events if a.unit_basis == "as_traded"]
    as_traded_factors = split_divisors([a.action_date for a in as_traded_divs], actions) if as_traded_divs else []
    div_by_date: dict[date, float] = {}
    for a in div_events:
        if a.unit_basis == "split_adjusted":
            assert a.amount is not None
            div_by_date[a.action_date] = div_by_date.get(a.action_date, 0.0) + a.amount
    for a, div_f in zip(as_traded_divs, as_traded_factors, strict=True):
        assert a.amount is not None
        div_by_date[a.action_date] = div_by_date.get(a.action_date, 0.0) + (a.amount / float(div_f))

    # Map each dividend to its ex-date bar, or the first bar >= action_date if ex-date has no bar
    bar_dates = [b.trade_date for b in split_bars]
    div_by_bar_idx: dict[int, float] = {}
    for ex_d, amt in div_by_date.items():
        if ex_d <= bar_dates[0] or ex_d > bar_dates[-1]:
            continue
        pos = bisect_right(bar_dates, ex_d)
        idx = pos - 1 if pos > 0 and bar_dates[pos - 1] == ex_d else pos
        if 0 <= idx < len(split_bars):
            div_by_bar_idx[idx] = div_by_bar_idx.get(idx, 0.0) + amt

    # Walk backward across split_bars so latest price equals current close
    n = len(split_bars)
    multipliers = [1.0] * n
    running_mult = 1.0
    for i in range(n - 1, -1, -1):
        multipliers[i] = running_mult
        b = split_bars[i]
        cash_div = div_by_bar_idx.get(i, 0.0)
        if cash_div > 0 and b.close > 0:
            running_mult *= b.close / (b.close + cash_div)

    return [
        ResolvedBar(
            instrument_id=b.instrument_id,
            trade_date=b.trade_date,
            provider=b.provider,
            basis=b.basis,
            currency=b.currency,
            price_unit=b.price_unit,
            open=(b.open * m) if b.open is not None else None,
            high=(b.high * m) if b.high is not None else None,
            low=(b.low * m) if b.low is not None else None,
            close=b.close * m,
            volume=b.volume,
            is_final=b.is_final,
            adjustment_mode="total_return",
        )
        for b, m in zip(split_bars, multipliers, strict=True)
    ]
