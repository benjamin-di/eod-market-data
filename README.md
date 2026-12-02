# eod-market-data

Zero-dependency Python 3.11+ EOD market-data SQLite foundation, official exchange & central-bank feeds, exact rational split/total-return adjustment, and MCP-ready `QueryService`.

## Architecture

- **Zero-dependency core (`pip install eod-market-data`):** Pure Python 3.11+ stdlib (`sqlite3`, `urllib.request`, `csv`, `json`, `zoneinfo`). No `pandas`, `numpy`, `requests`, or `yfinance` required for core storage, reads, exports, or official no-key feeds.
- **SQLite schema is the contract (`MarketDB` & `ReadStore`):** 7 `STRICT` / `WITHOUT ROWID` tables (`instruments`, `identifiers`, `ingest_runs`, `eod_bars`, `eod_points`, `corporate_actions`, `source_policy`) plus `fx_rates` and `yield_curves` views.
  - **Two fact shapes:** `eod_bars` (provider-keyed OHLCV, `NULL` for missing fields — never clobbering across providers) and `eod_points` (closed field vocabulary covering `fx_rate`, `yield_pct`, `clean_price_pct`, `nav`, `market_cap`, `shares_outstanding`, `ytm_pct`).
  - **One write door:** `MarketDB.ingest(Batch)` — transactional, idempotent, lineage-tracked (`ingest_runs`), usable by pull sources, bulk dumps, pushed broker files, async scrapers, and MCP hosts alike.
  - **Two open modes:** `ReadStore.open(path)` for live WAL databases (`mode=ro`) and `ReadStore.open_snapshot(path)` (`immutable=1`) for `VACUUM INTO` snapshots exported via `MarketDB.export_snapshot()`.
- **Official & optional sources (`eod_market_data.sources`):**
  - `lse`: official LSE native closes (`XLON`, unadjusted, `GBX -> GBP`, `volume=None`).
  - `euronext`: official Euronext CSV (`XPAR`, `XAMS`, `XBRU`, `XLIS`, `XMIL`, `XDUB`, `XOSL`, ISIN-verified).
  - `hkex`: official HKEX Daily Quotations bulk (`XHKG`, `venue_date` granularity — 1 fetch for all tracked symbols).
  - `nasdaq`: official Nasdaq historical JSON covering both Nasdaq (`XNAS`) and NYSE (`XNYS`) equities.
  - `treasury`: official US Treasury par-yield curve CSV (all published tenors into `eod_points`).
  - `twelvedata`: instance-scoped rate-limited FX & equity source.
  - `ecb` (`[centralbank]`): official 16:00 CET ECB FX reference rates via `centralbank-data>=0.8.1`.
  - `yfinance` (`[yfinance]`): optional Yahoo Finance OHLCV + splits + dividends source.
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

# Audit cross-provider divergence, jumps, staleness, and FX coverage
eod-data check --db market.sqlite3

# Export resolved bars (csv, json, or legacy-csv) and immutable-safe snapshots
eod-data export --db market.sqlite3 --out bars.csv
eod-data snapshot --db market.sqlite3 --out market-snapshot.sqlite3
```

## License

MIT — see [LICENSE](LICENSE).
