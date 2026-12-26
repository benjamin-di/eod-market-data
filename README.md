# eod-market-data

**Build a local market database from official exchanges and central banks.** Fetch end-of-day prices, FX rates, yield curves and commodities into SQLite. See who published each observation, refresh missing sessions and query the same file offline from Python, SQL or an MCP client.

[![CI](https://github.com/benjamin-di/eod-market-data/actions/workflows/ci.yml/badge.svg)](https://github.com/benjamin-di/eod-market-data/actions/workflows/ci.yml) · [PyPI](https://pypi.org/project/eod-market-data/) · Python 3.11+ · No third-party dependencies in the core · [MIT](https://github.com/benjamin-di/eod-market-data/blob/main/LICENSE) · [Changelog](https://github.com/benjamin-di/eod-market-data/blob/main/CHANGELOG.md)

## Get the US Treasury yield curve

Run these commands in a new directory. The first lookup needs internet access. No API key, configuration file or database server is required.

```bash
pip install eod-market-data
eod-data get "US 10Y" --db market.db
eod-data get UST_PAR --db market.db --offline
```

The first lookup creates `market.db` and tracks the 10-year yield. Treasury publishes maturities together, so the second command can read the whole par yield curve offline. Look for `"status": "ok"` and check the date. Here is an abbreviated, synthetic first result.

```json
{"status":"ok", "series_id":"UST_PAR:10Y", "date":"2025-06-16",
 "value":0.0425, "unit":"decimal_fraction", "provider":"treasury"}
```

**0.0425 means 4.25%.** To calculate the 10-year minus 2-year spread in basis points, read both maturities from the same observation date.

```python
from datetime import date

from eod_market_data import ReadStore

store = ReadStore.open("market.db")
curve, day = store.yield_curve("UST_PAR", date.today())
if {"2Y", "10Y"} <= curve.keys():
    spread = (curve["10Y"] - curve["2Y"]) * 10_000
    print(f"{day}  10Y − 2Y = {spread:+.0f} bp")
else:
    print("No recent 2Y/10Y pair. Run eod-data sync --db market.db and check the report.")
```

![Synthetic Treasury par yields by maturity. The two-year yield is 3.95% and the ten-year yield is 4.25%, a spread of 30 basis points.](https://github.com/benjamin-di/eod-market-data/raw/refs/heads/main/examples/curve.svg)

[Download the chart script](https://github.com/benjamin-di/eod-market-data/raw/refs/heads/main/examples/curve.py) and run `python curve.py market.db` to plot your data, or `python curve.py` to reproduce the synthetic example. Both write `curve.svg` in the current directory.

## Keep the database current

`get` looks locally first. A repeat lookup can return an older observation. Use `sync` to refresh tracked sources, then `status` to check for overdue publications.

```bash
eod-data sync --db market.db
eod-data status --db market.db
```

- **No result?** A first fetch can exit successfully with `"status": "empty"`. Check the JSON and run `sync` for a per-source report. If Treasury has published no recent curve, the Python example above skips the calculation. Its default lookback is seven calendar days.
- **Scheduled jobs** can use `sync` (exit 1 on a source failure) and `status` (exit 2 if overdue). Successful tasks are saved even when another fails. Publication delays vary. The core uses weekday calendars. Install `[calendars]` for supported exchange holidays.

## What can I track?

| Data | Selected sources | Access |
| --- | --- | --- |
| Shares and ETFs | Nasdaq, LSE, Euronext, HKEX, NSE, BSE, TWSE, B3 | Core |
| Government yields and overnight rates | US Treasury, New York Fed, Bank of Canada, Japan Ministry of Finance | Core |
| FX reference rates | European Central Bank, Bank of Canada | Core |
| Swaps and overnight index swaps | DTCC, Bank of England | Core |
| Volatility and futures | Cboe, HKEX, TAIFEX, NSE | Core |
| Commodities | US Energy Information Administration, World Bank | Core |
| Frankfurt listings | Börse Frankfurt | `[frankfurt]` |
| Additional central-bank series | ECB yield curves, Bundesbank, SNB | `[centralbank]` |
| Optional providers | Yahoo Finance via `[yfinance]`, Twelve Data and Alpha Vantage via API keys | Provider terms apply |

Use this for end-of-day research, portfolio reporting and repeatable backtests. Feeds have different publication schedules, history limits and terms of use. Some provide only recent observations. Check each provider's terms before redistributing data. The MIT license covers the software.

## More ways to use the same file

### Look up exchange rates

```bash
eod-data get "EUR/USD" --db market.db
eod-data get "EUR/USD" --db market.db --offline
```

The ECB feed works with the core install. EUR/USD is USD per euro. The initial fetch can return a point (`value`, `date`), while a cached FX lookup returns `rate` and `obs_date`.

### Track a listing and export prices

```bash
eod-data search "AAPL" --currency USD
eod-data track "AAPL" --currency USD --db market.db --sync
eod-data export --db market.db --out bars.csv
```

If `track` offers multiple listings, check the venue and rerun it with `--pick N` using its candidate number. Check `bars_upserted` and any errors. `export` writes price bars only, split-adjusted by default. Use `--adjustment as_traded` or `--adjustment total_return` for other bases. Adjustments depend on the available corporate actions.

### Inspect the source in SQL

Query the `yield_curves` and `fx_rates` views directly. For example, run this against `market.db` to inspect recent Treasury observations.

```sql
SELECT trade_date, provider, ROUND(100 * yield_pct, 2) AS yield_percent
FROM yield_curves
WHERE series_id = 'UST_PAR:10Y' AND provider = 'treasury'
ORDER BY trade_date DESC
LIMIT 5;
```

For a reproducible analysis, save a self-contained copy with `eod-data snapshot --db market.db --out research.db` and read it with `ReadStore.open_snapshot("research.db")`.

### Connect an MCP client

Install `pip install "eod-market-data[mcp]"`. Configure your client's stdio server command as `eod-data-mcp` with arguments `--db` and the absolute path to your populated database. Ask for the US Treasury curve as of a date in the database using `eod_get_yield_curve` with `curve_id="UST_PAR"` and `on="YYYY-MM-DD"`. Run `sync` separately to refresh the file.

## Installation and reference

Install individual extras as needed, for example `pip install "eod-market-data[calendars,yaml]"`. The `[all]` extra includes `calendars`, `centralbank`, `frankfurt`, `pandas`, `yaml` and `yfinance`. Install `[mcp]` separately for the server.

- [Storage, provider selection and units](https://github.com/benjamin-di/eod-market-data/blob/main/docs/storage.md)
- [Synthetic universe configuration](https://github.com/benjamin-di/eod-market-data/blob/main/examples/universe.json) for planning a batch import
- [Report a problem](https://github.com/benjamin-di/eod-market-data/issues) with a minimal example and synthetic data
