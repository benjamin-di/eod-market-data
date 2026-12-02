# Changelog

## [0.2.2] - 2026-12-02

### Added

- Added `[centralbank]` optional extra (`centralbank-data>=0.8.1,<1`, also included in `[all]`) for official ECB FX reference rates via `CentralBankFxSource`.

### Upgrade

- Action required: None (`pip install "eod-market-data[centralbank]"` enables `CentralBankFxSource`).
- Rollback: Pin `eod-market-data==0.2.1`.

## [0.2.1] - 2026-12-02

### Fixed

- Preserve `corporate_actions` source-policy fallback ordering when `ReadStore.series()` is called with an explicit bar-only `providers` list.
- Align `CHANGELOG.md` upgrade section with the fleet release-notes format.

### Upgrade

- Action required: None for new `MarketDB` / `ReadStore` callers; legacy v0.1 CSV callers should install `eod-market-data[all]` or migrate to `MarketDB` via `eod-data import`.
- Rollback: Pin `eod-market-data==0.1.0` if reverting to the legacy CSV-only package.

## [0.2.0] - 2026-12-02

### Added

- **Zero-dependency pure-Python 3.11+ core** (`dependencies = []`; optional extras `[yfinance]`, `[calendars]`, `[pandas]`, `[yaml]`, `[mcp]`, `[all]`).
- **Normalized 7-table SQLite foundation (`MarketDB` & `ReadStore`)**:
  - `STRICT` / `WITHOUT ROWID` schema (`instruments`, `identifiers`, `ingest_runs`, `eod_bars`, `eod_points`, `corporate_actions`, `source_policy`) plus `fx_rates` and `yield_curves` SQL views.
  - One transactional `MarketDB.ingest(Batch)` write door with provider-immutable adjustment basis, atomic `ReplaceWindow` refreshes, exact rational split ratios, and `export_snapshot()` (`VACUUM INTO`) for `immutable=1` read-only mounts.
  - Exact rational split adjustment and backward dividend total-return compounding (`actions.py`).
- **Unified pull/bulk sources (`eod_market_data.sources`)** using stdlib `urllib.request` and instance-scoped rate limiters:
  - New **Euronext CSV** source (`XPAR`, `XAMS`, `XBRU`, `XLIS`, `XMIL`, `XDUB`, `XOSL`, ISIN-verified).
  - Bulk `venue_date` **HKEX** parser, **LSE** (`volume=None`, `GBX -> GBP`), **Nasdaq/NYSE**, **US Treasury** (all published tenors incl. `1.5M`/`2M`/`4M`), **Twelve Data**, optional **ECB FX (`centralbank-data`)**, and optional **yfinance**.
- **Serving, quality, & exports:**
  - `QueryService` (JSON-safe, bounded pagination/cursors, closed typed error envelopes) and mountable read-only MCP tool registration (`mcp_server.register`).
  - Cross-provider close reconciliation and integrity checker (`quality.check_db`).
  - Streaming CSV/JSON exporters (`exporters.py`), lossless v0.1 legacy CSV bridge (`legacy_csv.py`), JSON/YAML config loader (`config.py`), and unified `eod-data` CLI (`init`, `sync`, `check`, `inspect`, `export`, `import`, `snapshot`).

### Upgrade

- Action required: Install `eod-market-data[all]` if using legacy v0.1 submodules (`store`, `calendar`, `providers`, `universe`); new callers use zero-dependency `MarketDB`, `ReadStore`, `QueryService`, and `eod_market_data.sources`.
- Rollback: Pin `eod-market-data==0.1.0` if reverting to the legacy CSV-only package.

## [0.1.0] - 2026-11-29

### Added

- Initial standalone release of `eod-market-data`:
  - Canonical long-format CSV store with atomic writes, idempotent `upsert_series`, `replace_other_sources` protection, and `series_columns` / `series_matrix` views (`store`).
  - Holiday- and DST-aware multi-venue exchange calendars with `XATH` (Athens) and STOXX dissemination support (`calendar`).
  - Split-event `Source` parser and cumulative split-divisor helpers (`splits`).
  - YAML-driven `UniverseConfig` and `Security` model plus `GapFillProvider` plugin protocol (`universe`, `providers.base`).
  - Official and keyed providers: `yfinance`, `twelvedata` (EOD FX, equities, 17:00 NY spot gold), `alphavantage`, `lse`, `exchange_closes` (Nasdaq/HKEX), and `treasury` (US Treasury par-yield CSV).
  - Append-only FX backfill (`fx_backfill`) and `eod-data` CLI (`inspect`, `treasury`, `gold-spot`, `backfill-fx`).

### Upgrade

- Action required: None (initial release).
- Rollback: Not applicable.
