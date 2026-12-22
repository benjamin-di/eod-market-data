"""Single FX resolution engine shared by `fx_rate`, `fx_series`, and the JSON exports (stdlib only).

`FxBook` holds stored `fx_rate` observations in memory and values any pair on any date from a
direct pair, its inverse, or one pivot currency. Every reader goes through `walk()`, so the spot
rate for a date is always the last point of the series ending on that date.

Selection order for one date:

1. the newest observation (for a pivot, the older of its two legs),
2. one provider for the whole rate before a mix of two providers,
3. provider policy order,
4. direct, then inverse, then pivot.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import date, timedelta

SAME_PROVIDER_PIVOTS: tuple[str, ...] = ("CAD", "USD", "HKD", "XDR", "EUR")
CROSS_PROVIDER_PIVOTS: tuple[str, ...] = ("USD", "CAD", "EUR", "HKD", "XDR")


def normalize_ccy(ccy: str) -> str:
    """Upper-case a currency code and map the colloquial `RMB` to `CNY` (`CNH` stays distinct)."""
    clean = ccy.strip().upper()
    return "CNY" if clean == "RMB" else clean


def candidate_series_ids(base: str, quote: str) -> list[str]:
    """Return every stored pair that can contribute to `base/quote` directly or through one pivot."""
    sids = {f"{base}/{quote}", f"{quote}/{base}"}
    for pivot in SAME_PROVIDER_PIVOTS:
        if pivot not in (base, quote):
            sids.update((f"{base}/{pivot}", f"{pivot}/{base}", f"{pivot}/{quote}", f"{quote}/{pivot}"))
    return sorted(sids)


@dataclass(frozen=True)
class FxValue:
    """One resolved rate: `rate` units of quote per base, valued on `on`.

    `obs_date` is the observation date of the oldest leg, `newest_leg` that of the most recent one.
    """

    on: date
    obs_date: date
    rate: float
    provider: str
    newest_leg: date
    is_final: bool = True


@dataclass(frozen=True)
class _Leg:
    obs_date: date
    rate: float
    provider: str
    inverted: bool
    is_final: bool


def _cross(on: date, leg_a: _Leg, leg_b: _Leg, provider: str, pivot: str) -> FxValue:
    return FxValue(
        on=on,
        obs_date=min(leg_a.obs_date, leg_b.obs_date),
        rate=leg_a.rate * leg_b.rate,
        provider=f"{provider} (via {pivot})",
        newest_leg=max(leg_a.obs_date, leg_b.obs_date),
        is_final=leg_a.is_final and leg_b.is_final,
    )


class FxBook:
    """In-memory FX observations with provider-policy-aware resolution."""

    def __init__(
        self,
        rows: Iterable[tuple[str, date, str, float, bool]],
        *,
        policy: Sequence[str] = (),
        allowed: Iterable[str] | None = None,
    ) -> None:
        """Load `(series_id, trade_date, provider, value, is_final)` rows; `allowed` restricts providers when given."""
        permitted = set(allowed) if allowed is not None else None
        obs: dict[tuple[str, str], dict[date, float]] = {}
        providers: set[str] = set()
        self._provisional: set[tuple[str, str, date]] = set()
        for raw_sid, d, prov, raw, is_final in rows:
            if permitted is not None and prov not in permitted:
                continue
            val = float(raw)
            if not math.isfinite(val) or val <= 0:
                continue
            sid = raw_sid.strip().upper()
            obs.setdefault((sid, prov), {})[d] = val
            if not is_final:
                self._provisional.add((sid, prov, d))
            providers.add(prov)
        self._dates: dict[tuple[str, str], list[date]] = {key: sorted(by_d) for key, by_d in obs.items()}
        self._values = obs
        self._rank = {p: i for i, p in enumerate(dict.fromkeys(policy))}
        ranked = [p for p in self._rank if p in providers]
        unranked = tuple(sorted(p for p in providers if p not in self._rank))
        # Providers outside the policy share one rank: directness decides between them, then name.
        self._groups: list[tuple[str, ...]] = [(p,) for p in ranked]
        if unranked:
            self._groups.append(unranked)
        self._ordered = [*ranked, *unranked]

    def series_ids(self) -> set[str]:
        return {sid for sid, _prov in self._dates}

    @property
    def providers(self) -> list[str]:
        return list(self._ordered)

    def same_day_rates(self, base: str, quote: str, provider: str) -> Iterator[tuple[date, float]]:
        """Yield one provider's own rate for every date on which all of its legs were observed."""
        for d in sorted(self.observation_dates(candidate_series_ids(base, quote))):
            hit = self._single_provider(base, quote, provider, d, d)
            if hit is not None:
                yield (d, hit[1].rate)

    def observation_dates(self, series_ids: Iterable[str]) -> set[date]:
        wanted = set(series_ids)
        return {d for (sid, _prov), dates in self._dates.items() if sid in wanted for d in dates}

    def _latest(self, sid: str, prov: str, floor: date, on: date) -> tuple[date, float] | None:
        dates = self._dates.get((sid, prov))
        if not dates:
            return None
        idx = bisect_right(dates, on) - 1
        if idx < 0 or dates[idx] < floor:
            return None
        d = dates[idx]
        return (d, self._values[(sid, prov)][d])

    def _leg(self, src: str, dst: str, prov: str, floor: date, on: date) -> _Leg | None:
        """Newest direct or inverse quote from one provider (direct wins on equal dates)."""
        direct = self._latest(f"{src}/{dst}", prov, floor, on)
        inverse = self._latest(f"{dst}/{src}", prov, floor, on)
        if direct is not None and (inverse is None or direct[0] >= inverse[0]):
            return _Leg(direct[0], direct[1], prov, False, (f"{src}/{dst}", prov, direct[0]) not in self._provisional)
        if inverse is not None:
            final = (f"{dst}/{src}", prov, inverse[0]) not in self._provisional
            return _Leg(inverse[0], 1.0 / inverse[1], prov, True, final)
        return None

    def _legs(self, src: str, dst: str, floor: date, on: date) -> list[_Leg]:
        """Every provider's newest quote for one leg, in policy order."""
        return [leg for p in self._ordered if (leg := self._leg(src, dst, p, floor, on)) is not None]

    def _provider_rank(self, provider: str) -> int:
        return self._rank.get(provider, len(self._rank))

    def _mixed_providers(self, base: str, quote: str, floor: date, on: date) -> FxValue | None:
        """Best cross whose legs may come from two providers: newest, then highest-ranked pair."""
        best: tuple[tuple[int, int, int, int], FxValue] | None = None
        for idx, pivot in enumerate(CROSS_PROVIDER_PIVOTS):
            if pivot in (base, quote):
                continue
            legs_a, legs_b = self._legs(base, pivot, floor, on), self._legs(pivot, quote, floor, on)
            if not legs_a or not legs_b:
                continue
            obs = min(max(leg.obs_date for leg in legs_a), max(leg.obs_date for leg in legs_b))
            # The older leg sets the date, so any provider at least that fresh may supply the other one.
            leg_a = next(leg for leg in legs_a if leg.obs_date >= obs)
            leg_b = next(leg for leg in legs_b if leg.obs_date >= obs)
            ranks = sorted((self._provider_rank(leg_a.provider), self._provider_rank(leg_b.provider)), reverse=True)
            key = (-obs.toordinal(), ranks[0], ranks[1], idx)
            if best is None or key < best[0]:
                names = leg_a.provider if leg_a.provider == leg_b.provider else f"{leg_a.provider}+{leg_b.provider}"
                best = (key, _cross(on, leg_a, leg_b, names, pivot))
        return best[1] if best is not None else None

    def _single_provider(self, base: str, quote: str, prov: str, floor: date, on: date) -> tuple[int, FxValue] | None:
        """Best rate built from one provider only, with its directness rank (0 direct, 1 inverse, 2+ pivot)."""
        best: tuple[int, FxValue] | None = None
        leg = self._leg(base, quote, prov, floor, on)
        if leg is not None:
            label = f"{prov} (inverted)" if leg.inverted else prov
            best = (int(leg.inverted), FxValue(on, leg.obs_date, leg.rate, label, leg.obs_date, leg.is_final))
            if leg.obs_date == on:
                return best
        for idx, pivot in enumerate(SAME_PROVIDER_PIVOTS):
            if pivot in (base, quote):
                continue
            leg_a = self._leg(base, pivot, prov, floor, on)
            if leg_a is None:
                continue
            leg_b = self._leg(pivot, quote, prov, floor, on)
            if leg_b is None:
                continue
            obs = min(leg_a.obs_date, leg_b.obs_date)
            if best is None or obs > best[1].obs_date:
                best = (
                    2 + idx,
                    _cross(on, leg_a, leg_b, prov, pivot),
                )
                if obs == on:
                    return best
        return best

    def value(self, base: str, quote: str, on: date, *, max_staleness_days: int = 7) -> FxValue | None:
        """Value `base/quote` on `on`, carrying each leg forward at most `max_staleness_days`."""
        if base == quote:
            return FxValue(on, on, 1.0, "identity", on)
        floor = on - timedelta(days=max_staleness_days)
        best: FxValue | None = None
        for group in self._groups:
            hits = [
                (path, prov, val)
                for prov in group
                if (found := self._single_provider(base, quote, prov, floor, on)) is not None
                for path, val in (found,)
            ]
            if not hits:
                continue
            _path, _prov, top = min(hits, key=lambda h: (-h[2].obs_date.toordinal(), h[0], h[1]))
            if best is None or top.obs_date > best.obs_date:
                best = top
            if best.obs_date == on:
                return best
        mixed = self._mixed_providers(base, quote, floor, on)
        return mixed if mixed is not None and (best is None or mixed.obs_date > best.obs_date) else best

    def walk(
        self,
        base: str,
        quote: str,
        *,
        start: date | None = None,
        end: date | None = None,
        max_staleness_days: int = 7,
    ) -> Iterator[FxValue]:
        """Yield one value per date on which the chosen rate gained an observation, oldest first.

        `obs_date` never moves backwards: a date on which only one leg updated is skipped when an
        earlier point already rests on fresher data. Pure carry-forward days are not repeated.
        """
        dates = self.observation_dates(candidate_series_ids(base, quote))
        newest_obs: date | None = None
        for d in sorted(dates):
            if (start is not None and d < start) or (end is not None and d > end):
                continue
            val = self.value(base, quote, d, max_staleness_days=max_staleness_days)
            if val is None or val.newest_leg != d or (newest_obs is not None and val.obs_date < newest_obs):
                continue
            newest_obs = val.obs_date
            yield val

    def rate(self, base: str, quote: str, on: date, *, max_staleness_days: int = 7) -> FxValue | None:
        """Return the last `walk()` point on or before `on` whose data is within `max_staleness_days`."""
        if base == quote:
            return FxValue(on, on, 1.0, "identity", on)
        floor = on - timedelta(days=max_staleness_days)
        last: FxValue | None = None
        for val in self.walk(base, quote, start=floor, end=on, max_staleness_days=max_staleness_days):
            last = val
        return last if last is not None and last.obs_date >= floor else None
