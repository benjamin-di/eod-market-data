# Convert a Nasdaq close to euros

To express an AAPL close in euros, match it to the ECB reference rate for the
same date. Start in an empty directory with Python 3.11+ and internet access.

```bash
python -m pip install eod-market-data
eod-data track AAPL --currency USD --db eod.db --sync
eod-data get "EUR/USD" --db eod.db
```

Check that `tracked.instrument_id` is `XNAS:AAPL:USD`. If `track` reports
`ambiguous`, find that listing in its candidates and rerun the command with
`--pick N`, replacing `N` with its `pick` number. Look for a positive
`bars_upserted` count on the first import and an FX result with
`"status": "ok"` and provider `ecb`.

## Keep every close, even on ECB holidays

EUR/USD quotes dollars per euro, so divide the USD price by the rate.
Save this as `euros.py` beside `eod.db` and run `python euros.py`.

```python
import sqlite3

db = sqlite3.connect("file:eod.db?mode=ro", uri=True)
rows = db.execute("""
    SELECT b.trade_date, b.close, f.rate
    FROM eod_bars AS b
    LEFT JOIN fx_rates AS f
      ON f.trade_date = b.trade_date
     AND f.series_id = 'EUR/USD' AND f.provider = 'ecb' AND f.rate > 0
    WHERE b.instrument_id = 'XNAS:AAPL:USD' AND b.provider = 'nasdaq'
    ORDER BY b.trade_date DESC
    LIMIT 5
""").fetchall()
db.close()

if not rows:
    raise SystemExit("No Nasdaq closes for XNAS:AAPL:USD. Check the track report.")
for day, usd, rate in rows:
    result = "EUR missing" if rate is None else f"/ {rate} = EUR {usd / rate:.2f}"
    print(f"{day}  USD {usd:.2f}  {result}")
```

Synthetic output (first two rows)

```text
2026-12-23  USD 125.00  / 1.25 = EUR 100.00
2026-12-22  USD 125.00  EUR missing
```

The first row values one share at EUR 100. The FX conditions belong in the
`LEFT JOIN` so a missing, zero or negative rate leaves the close visible
with no conversion. There is no forward fill. The ECB publishes its reference rate
before the Nasdaq close, so the conversion only approximates the euro value
at the close. Nasdaq closes are split-adjusted. Use share counts on the same
basis and avoid applying splits twice.

## If rows are missing

Check `errors` in the tracking report and run `eod-data sync --db eod.db`.
A cached `get` can show an older rate. Compare the dates in `fx_rates` and
`eod_bars` before treating a holiday gap as a failed import.

[Quick start](../README.md) · [Providers](providers.md) · [Storage](storage.md) · [Daily refresh](daily-refresh.md)
