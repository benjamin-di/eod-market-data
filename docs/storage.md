# Working with a local market database

Use `MarketDB` to write, `ReadStore.open(path)` to read a live database and
`ReadStore.open_snapshot(path)` for an immutable copy made by
`MarketDB.export_snapshot()`. A live database can have an active write-ahead
log. Use the snapshot command to capture committed data in one file.

## Bring your own prices

This example runs offline in an empty directory. It ingests one synthetic
closing price and shows the provider selected for the result.

```python
from datetime import date

from eod_market_data import Bar, Batch, Instrument, MarketDB, QueryService, ReadStore

db = MarketDB("demo.db")
db.set_source_policy("bars", ["manual", "lse"])
symbol = "XLON:DEMO:GBP"
db.ingest(
    Batch(
        source="example",
        instruments=(Instrument(symbol, "equity", "currency", "GBP", "XLON", "Demo"),),
        bars=(Bar(symbol, date(2025, 6, 16), "manual", 80.47, "unadjusted"),),
    )
)
service = QueryService(ReadStore.open("demo.db"))
print(service.get_latest(symbol)["bar"])
```

## What is stored?

- `instruments` and `identifiers` link a listing to its identifiers. `ingest_runs`
  records imports. Each `MarketDB.ingest(Batch)` writes transactionally.
- `eod_bars` keeps open, high, low, close and volume by provider. Missing fields
  are null. `corporate_actions` holds split and dividend records. Regular and
  special dividends on the same ex-date are summed per instrument and provider.
- `eod_points` holds dated observations including yields, FX rates, clean prices
  and net asset values. The `fx_rates` and `yield_curves` views retain the provider
  and run ID. `yield_pct` and `ytm_pct` use decimal fractions (0.05 means 5%).
  A `clean_price_pct` of 99.5 means 99.5% of par.
- `source_policy` stores provider preferences. FX resolution uses the newest
  observation first, then provider preference, then a direct quote over a cross.
  `source_health` records sync progress. Run `eod-data check --db market.db`
  to investigate provider differences, price jumps and staleness.

## Plan a batch

From a source checkout, run the following commands at the repository root.
The [sample universe](../examples/universe.json) uses invented identifiers.
Replace them with listings supported by your providers before fetching data.

```bash
eod-data init --db plan.db --config examples/universe.json
eod-data sync --db plan.db --config examples/universe.json --dry-run
```

To embed read tools in a Python MCP server, pass a `QueryService` to
`eod_market_data.mcp_server.register(server, service)`.
