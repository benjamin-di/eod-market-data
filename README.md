# eod-market-data

**Save end-of-day prices, exchange rates and yield curves in one SQLite file.** Fetch data from exchanges and central banks, then query it offline with Python or SQL. Every observation keeps its date and provider. No database server required.

[![CI](https://github.com/benjamin-di/eod-market-data/actions/workflows/ci.yml/badge.svg)](https://github.com/benjamin-di/eod-market-data/actions/workflows/ci.yml) · [PyPI](https://pypi.org/project/eod-market-data/) · Python 3.11+ · Zero dependencies in the core · [MIT](https://github.com/benjamin-di/eod-market-data/blob/main/LICENSE)

## Get the US Treasury yield curve

Start in an empty directory. You need internet access for the first lookup. No API key or configuration file is required.

```bash
pip install eod-market-data
eod-data get "US 10Y" --db eod.db
eod-data get UST_PAR --db eod.db --offline
```

Treasury publishes maturities together. Asking for the 10-year yield also saves the other published maturities in `eod.db`. The last command reads them offline. Check for `"status": "ok"` and look at `curve_date` to see which day you got.

![Synthetic US Treasury par curve. The two-year yield is 3.95% and the ten-year yield is 4.25%.](https://github.com/benjamin-di/eod-market-data/raw/refs/heads/main/examples/curve.svg)

In this synthetic example the 10-year yield sits **30 basis points** above the 2-year yield. The database stores 4.25% as `0.0425`. [Plot your own curve](https://github.com/benjamin-di/eod-market-data/blob/main/docs/treasury.md) with the included Python script.

## Try a workflow

[Open in Colab](https://colab.research.google.com/github/benjamin-di/eod-market-data/blob/main/examples/market-data.ipynb) · [View the Jupyter notebook](https://github.com/benjamin-di/eod-market-data/blob/main/examples/market-data.ipynb)

The notebook starts with synthetic data. You can run it offline after installation or choose to fetch live observations.

- [Calculate the 10Y minus 2Y spread](https://github.com/benjamin-di/eod-market-data/blob/main/docs/treasury.md) using two yields from the same day.
- [Convert US stock prices to euros](https://github.com/benjamin-di/eod-market-data/blob/main/docs/stock-in-euros.md) using Nasdaq closes and ECB reference rates. Spot the dates missing an FX rate.
- [Refresh a database daily](https://github.com/benjamin-di/eod-market-data/blob/main/docs/daily-refresh.md), flag overdue feeds and save a portable snapshot.

## Query the file from Python

Run this in the directory where you created `eod.db`. Reads stay local.

```python
from eod_market_data import QueryService, ReadStore

market = QueryService(ReadStore.open("eod.db"))
result = market.get("US 10Y")
if result["status"] == "ok":
    print(result["date"], result["provider"], f"{result['value']:.2%}")
else:
    print(result["status"])
```

You can also query the `yield_curves`, `fx_rates` and `eod_bars` tables and views in SQLite. See [storage, units and provider selection](https://github.com/benjamin-di/eod-market-data/blob/main/docs/storage.md) for an offline import example.

## Keep a research dataset

Use `get` for lookups and `sync` to refresh tracked data. A cached result can be old. A failed first fetch can even exit successfully with `"status": "empty"`.

```bash
eod-data sync --db eod.db
eod-data status --db eod.db
```

A source failure makes `sync` exit 1 while preserving successful updates. Overdue sources make `status` exit 2. Once both reports look good, save a self-contained snapshot.

```bash
eod-data snapshot --db eod.db --out research.db
```

Open it with `ReadStore.open_snapshot("research.db")` to repeat an analysis after the live file changes.

## Market coverage

| Data | Selected providers |
| --- | --- |
| Stocks and ETFs | Nasdaq, LSE, Euronext, HKEX, NSE, BSE, TWSE, B3 |
| Government yields and overnight rates | US Treasury, New York Fed, Bank of Canada, Japan Ministry of Finance |
| FX reference rates | European Central Bank, Bank of Canada |
| Swaps, futures and volatility | DTCC, Bank of England, HKEX, TAIFEX, Cboe |
| Commodities | US Energy Information Administration, World Bank |

[Find a provider by market or identifier](https://github.com/benjamin-di/eod-market-data/blob/main/docs/providers.md) to check access, units and historical limits. This is end-of-day data. Some feeds offer only recent observations. The MIT license covers the software. Check each provider’s terms before redistributing data.

## Optional integrations

- The core uses weekday calendars. Install `pip install "eod-market-data[calendars]"` for supported exchange holidays.
- `[all]` includes `calendars`, `centralbank`, `frankfurt`, `pandas`, `yaml` and `yfinance`. ECB reference FX already works in the core.
- For MCP, install `pip install "eod-market-data[mcp]"` separately. Configure your client to launch `eod-data-mcp` over stdio with `--db` and the absolute path to your populated file. Ask for `UST_PAR` on a stored date using `eod_get_yield_curve`. Refresh the file separately.

[Changelog](https://github.com/benjamin-di/eod-market-data/blob/main/CHANGELOG.md) · [Report a problem](https://github.com/benjamin-di/eod-market-data/issues) with a minimal example using synthetic data. Contributions that add a provider should include an offline test and a coverage entry.
