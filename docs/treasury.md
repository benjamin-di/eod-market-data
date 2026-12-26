# Measure the US Treasury 10Y − 2Y spread

How much more does a ten-year Treasury yield than a two-year Treasury on the
same day? Start in an empty directory with Python 3.11+ and internet access.

```bash
python -m pip install eod-market-data
eod-data get "US 10Y" --db eod.db
eod-data get UST_PAR --db eod.db --offline
```

The first lookup creates `eod.db` and tracks `UST_PAR:10Y`. Treasury publishes
the other maturities in the same file, so the second lookup can read the par
curve offline. Check for `"status": "ok"`, provider `treasury` on the first
result and a `curve_date` on the second. The yields are decimal fractions,
so `0.0425` means 4.25%.

## Compare one curve date

Save this as `spread.py` beside `eod.db` and run `python spread.py`.

```python
from datetime import date

from eod_market_data import ReadStore

store = ReadStore.open("eod.db")
curve, day = store.yield_curve("UST_PAR", date.today(), providers=["treasury"])
if not {"2Y", "10Y"} <= curve.keys():
    raise SystemExit(f"No recent 2Y/10Y pair. Latest curve date: {day}")

short, long = curve["2Y"], curve["10Y"]
spread = (long - short) * 10_000
print(f"{day}  2Y {short:.2%}  10Y {long:.2%}  10Y − 2Y {spread:+.0f} bp")
```

Synthetic output

```text
2026-12-23  2Y 3.95%  10Y 4.25%  10Y − 2Y +30 bp
```

One basis point is 0.01 percentage points. Here the ten-year par yield is
30 basis points higher. A negative spread means this part of the curve is
inverted. This comparison of par yields excludes any gains or losses from
subsequent price changes.

![Synthetic Treasury par curve with 2Y at 3.95% and 10Y at 4.25%](../examples/curve.svg)

Save [curve.py](../examples/curve.py) in the same directory. Run `python curve.py`
to reproduce the synthetic chart or `python curve.py eod.db` to plot your own
selected maturities. Each run replaces `curve.svg`. You can also work through
the [market data notebook](../examples/market-data.ipynb).

## If a maturity is missing

A first `get` can exit zero with `"status": "empty"`. Run `eod-data sync --db eod.db`
and check the Treasury report. The Python lookup uses the latest curve up to
seven calendar days old. If that curve lacks either maturity, leave the spread
missing. Combining two different dates would mix changes over time with
differences between maturities.

[Quick start](../README.md) · [Providers](providers.md) · [Storage](storage.md) · [Daily refresh](daily-refresh.md)
