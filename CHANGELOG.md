# Changelog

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
