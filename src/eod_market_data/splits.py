"""Pure helpers for parsing split-event Source annotations and computing split divisors.

Raw daily closes in `market-data-history.csv` stay in as-traded share units; when a
split crosses a stored history boundary, the split day's `Source` carries
`; split event <k>` (or `; split event <k> (adjusted)` / `(same-unit)` when the
preceding close already shares the post-split unit).
"""

from __future__ import annotations

import math
import re

import pandas as pd

SPLIT_EVENT_RE = re.compile(
    r";\s*split event\s+([0-9]+(?:\.[0-9]+)?)(?:\s*\((adjusted|same-unit)\))?",
    re.IGNORECASE,
)


def parse_split_factor(source: object) -> float:
    """Return the cross-unit split multiplier from a Source string, or 1.0 when absent/same-unit."""
    if source is None:
        return 1.0
    m = SPLIT_EVENT_RE.search(str(source))
    if not m or m.group(2) is not None:
        return 1.0
    parsed = float(m.group(1))
    return parsed if math.isfinite(parsed) and parsed > 0 else 1.0


def cumulative_split_divisors(dates, sources) -> pd.Series:
    """Return date-ascending cumulative split divisors (product of strictly-later split factors).

    Dividing raw closes by the returned Series (`adj_close[t] = close_local[t] / cum_div[t]`)
    expresses every historical close in current (latest) post-split share units.
    """
    date_list = list(dates)
    source_list = list(sources)
    if len(date_list) != len(source_list):
        raise ValueError("dates and sources must have the same length")
    if not date_list:
        return pd.Series(dtype=float)

    pairs = sorted(
        ((d, parse_split_factor(s)) for d, s in zip(date_list, source_list, strict=True)),
        key=lambda item: item[0],
    )
    factor_by_date: dict = {}
    for d, factor in pairs:
        factor_by_date[d] = factor_by_date.get(d, 1.0) * factor

    div_by_date: dict = {}
    running = 1.0
    for d in sorted(factor_by_date, reverse=True):
        div_by_date[d] = running
        running *= factor_by_date[d]

    sorted_dates = [d for d, _ in pairs]
    return pd.Series([div_by_date[d] for d in sorted_dates], index=sorted_dates, dtype=float)


def has_unadjusted_split(sources) -> bool:
    """Return True if any Source string in `sources` marks an unadjusted cross-unit split."""
    return any(parse_split_factor(s) != 1.0 for s in sources)


def has_any_split_event(sources) -> bool:
    """Return True if any Source string in `sources` records a split event (adjusted or unadjusted)."""
    return any(s is not None and SPLIT_EVENT_RE.search(str(s)) is not None for s in sources)
