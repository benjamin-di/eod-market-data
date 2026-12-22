# eod-market-data

Zero-dependency Python 3.11+ EOD market-data SQLite foundation, official exchange & central-bank feeds, exact rational split/total-return adjustment, and MCP-ready `QueryService`.

## Architecture

- **Zero-dependency core (`pip install eod-market-data`):** Pure Python 3.11+ stdlib (`sqlite3`, `urllib.request`, `csv`, `json`, `zoneinfo`). No `pandas`, `numpy`, `requests`, or `yfinance` required for core storage, reads, exports, or official no-key feeds.
- **SQLite schema is the contract (`MarketDB` & `ReadStore`):** 7 `STRICT` / `WITHOUT ROWID` tables (`instruments`, `identifiers`, `ingest_runs`, `eod_bars`, `eod_points`, `corporate_actions`, `source_policy`) plus `fx_rates` and `yield_curves` views.
  - **Two fact shapes:** `eod_bars` (provider-keyed OHLCV, `NULL` for missing fields — never clobbering across providers) and `eod_points` (closed field vocabulary covering `fx_rate`, `yield_pct`, `clean_price_pct`, `nav`, `market_cap`, `shares_outstanding`, `ytm_pct`).
  - **One write door:** `MarketDB.ingest(Batch)` — transactional, idempotent, lineage-tracked (`ingest_runs`), usable by pull sources, bulk dumps, pushed broker files, async scrapers, and MCP hosts alike.
  - **Two open modes:** `ReadStore.open(path)` for live WAL databases (`mode=ro`) and `ReadStore.open_snapshot(path)` (`immutable=1`) for `VACUUM INTO` snapshots exported via `MarketDB.export_snapshot()`.
- **Official & optional sources (`eod_market_data.sources`):**
  - **Equities & ETFs:** `lse` (`XLON`), `euronext` (`XPAR`/`XAMS`/`XBRU`/`XLIS`/`XMIL`/`XDUB`/`XOSL`), `hkex` (`XHKG` bulk), `nasdaq` (`XNAS`/`XNYS`), `nse_cm` (`XNSE` UDiFF bulk), `bse_cm` (`XBOM` UDiFF bulk), `twse` (`XTAI` bulk), `b3` (`BVMF` COTAHIST bulk).
  - **Bonds & Rates:** `euronext` bonds (`pct_of_par` -> `clean_price_pct`), `treasury` (US par-yield curve), `nyfed` (`SOFR`/`EFFR`/`OBFR`/`BGCR`/`TGCR`), `boc_yields` (Bank of Canada sovereign yields), `centralbank` (`[centralbank]` — ECB yield curves, BoE, Bundesbank, SNB, Riksbank, Norges Bank, BIS).
  - **Futures & Volatility:** `nse_fo` (`XNSE` UDiFF F&O bulk), `hkex_futures` (`XHKF` HSI/HSCEI/HSTECH), `taifex` (`XTAF` TX/MTX), `cboe` (`VIX`/`VXN`/`SKEW`/`VVIX`).
  - **FX & Optional Aggregators:** `ecb` (`[centralbank]`), `boc` (Bank of Canada 26 CAD pairs), `twelvedata` (keyed), `yfinance` (`[yfinance]`).
- **One sync engine (`eod_market_data.sync`):** each task is fetched and stored on its own, so a failing source, series, or date never blocks the rest. "Not published yet" is a normal outcome, each source follows its own publication calendar, and history is backfilled once where the provider serves it.
- **Honest freshness:** `eod-data status` and the `eod_status` tool compare every series with its publisher's normal schedule and report `degraded` only when data is overdue.
- **Serving & MCP-as-a-library (`QueryService` & `mcp_server.register`):** Bounded, JSON-safe, closed-error-envelope query facade mountable onto any MCP server via `register(server, service)`.

## Installation

```bash
# Zero-dependency core (SQLite MarketDB, ReadStore, QueryService, official no-key sources, CLI)
pip install eod-market-data

# Optional extras
pip install "eod-market-data[calendars]"    # Holiday-exact exchange-calendars adapter
pip install "eod-market-data[yfinance]"     # Yahoo Finance source
pip install "eod-market-data[centralbank]"  # Official ECB FX via centralbank-data
pip install "eod-market-data[yaml]"         # YAML config loader
pip install "eod-market-data[mcp]"          # MCP server extra
pip install "eod-market-data[all]"          # calendars + yfinance + centralbank + pandas + yaml
```

## Quick start

```python
from datetime import date
from eod_market_data import Bar, Batch, Instrument, MarketDB, ReadStore
from eod_market_data.service import QueryService

db = MarketDB("market.sqlite3")
db.set_source_policy("bars", ["manual", "lse", "euronext", "yfinance"])
db.ingest(
    Batch(
        source="quickstart",
        instruments=(Instrument("XPAR:EURO:EUR", "equity", "currency", "EUR", "XPAR", "Euro Demo"),),
        bars=(Bar("XPAR:EURO:EUR", date(2026, 9, 18), "euronext", 80.47, "unadjusted", volume=2808975.0),),
    )
)

svc = QueryService(ReadStore.open("market.sqlite3"))
print(svc.get_latest("XPAR:EURO:EUR"))
```

### CLI

```bash
# Initialize a SQLite MarketDB from JSON/YAML config
eod-data init --db market.sqlite3 --config examples/universe.json

# Plan & sync missing EOD sessions
eod-data sync --db market.sqlite3 --config examples/universe.json --dry-run

# Is every source up to date? (exit 2 when one is overdue)
eod-data status --db market.sqlite3

# Audit cross-provider divergence, jumps, staleness, and FX coverage
eod-data check --db market.sqlite3

# Export resolved bars (csv, json, or legacy-csv) and immutable-safe snapshots
eod-data export --db market.sqlite3 --out bars.csv
eod-data snapshot --db market.sqlite3 --out market-snapshot.sqlite3
```

`eod-data sync` stores everything it can fetch and exits `1` when at least one source failed; the JSON report names it.

### Reading values

- **Yields are decimal fractions:** `yield_pct` and `ytm_pct` hold `0.05` for 5 %, despite the suffix. `clean_price_pct` is percent of par (`99.5`). Query responses carry an explicit `unit`.
- **FX:** `fx_rate(base, quote, on)` returns units of quote per base and always equals the last `fx_series` point. The newest observation wins, then your provider policy, then a direct quote over a cross.
- **Dividends:** one row per instrument, ex-date, and provider; a regular and a special dividend on the same day are summed.

## License

MIT — see [LICENSE](LICENSE).
