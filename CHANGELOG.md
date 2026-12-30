# Changelog

## [0.13.7] - 2026-12-30

### Security

- Require Python >=3.11.5 so the lockfile resolves only soupsieve 4.1.6 and drops the legacy 2.10 branch affected by CSS selector DoS advisories.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.13.6. The SQLite schema, CLI, and Python interfaces are unchanged.

## [0.13.6] - 2026-12-27

### Fixed

- Keep stored Yahoo Finance prices intact if a split refresh omits historical dates or contradicts the split that triggered it. The sync reports a failure so the missing history can be investigated.

### Upgrade

- Action required: none.
- Rollback: Compatible with 0.13.5 storage. The older version can discard history on an incomplete split refresh. Pause affected refreshes before reverting. Reverting cannot restore missing prices.

## [0.13.5] - 2026-12-26

### Changed

- Load exchange rates faster for a specific date or currency pair by letting SQLite skip unrelated history.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.13.4. The SQLite schema and stored prices are unchanged.

## [0.13.4] - 2026-12-26

### Fixed

- Make the first Treasury lookup easier to reproduce with an offline notebook and worked examples for yield spreads, same-date stock conversions and daily refresh checks.
- Document provider identifiers, access requirements and history limits alongside the examples.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.13.3. The database, CLI and Python interfaces are unchanged.

## [0.13.3] - 2026-12-26

### Fixed

- Fetch only the winning date's observations for single-point lookups. Long histories use one point query without changing field or provider selection.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.13.2. The SQLite schema and stored data are unchanged.

## [0.13.2] - 2026-12-26

### Fixed

- Start with a configuration-free Treasury lookup and show how to read the curve offline, refresh tracked series and calculate a spread.
- Clarify ECB access, optional dependencies, price exports and yield units. Include a reproducible yield curve chart and a local import example.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.13.1. CLI behavior and SQLite storage are unchanged.

## [0.13.1] - 2026-12-26

### Fixed

- Reorder `CHANGELOG.md` headings (`Changed`, `Added`, `Fixed`) to satisfy release-notes validation for public export.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.12.2; stored SQLite schema and data are unchanged.

## [0.13.0] - 2026-12-26

### Changed

- Unify `mcp_server.register` and `mcp_app.create_mcp_server` onto one FastMCP tool registration helper with schema-preserving async thread offload and conditional `eod_status`.
- Rewrite `ReadStore.search()` with a `WITH matched` CTE and a recursive-CTE loose index scan over the `eod_points` primary key (no schema change).
- Move Euronext Athens (`XATH`) calendar registration into `calendars.py` so core calendar modules no longer import legacy `calendar.py`.
- Extract shared safe XLSX XML parsing (with `workbook.xml.rels` resolution and bounds-checked shared strings) into `sources/_xlsx.py` for `swaps` and `commodities`.

### Added

- Add `adjustment` (default `"split"`) to `ReadStore.latest()`, `ReadStore.latest_batch()`, `QueryService.get_latest()`, and `QueryService.get_latest_batch()`.
- Expose optional `on` parameter on the `eod_get_latest` MCP tool.
- Include the `[calendars]` extra in the container image so production freshness checks honor exchange holiday calendars.

### Fixed

- Return split-adjusted pre-split closes and volumes from `get_latest(on=...)` while keeping mixed-basis instruments free of `BasisMismatchError`.
- Guard `ExchangeCalendarsAdapter` against `DateOutOfBounds` past calendar horizons with once-per-boundary logging and `WeekdaySessionCalendar` fallback/splicing.
- Retry up to 3 recent `venue_date` sessions in live candidate lookups when the newest session has not published yet.
- Clamp `BoerseFrankfurtSource` WebSocket timeouts to the active HTTP request budget, reuse a bounded module-level `ThreadPoolExecutor` in `symbology.resolve`, and send required headers with proper `_NO_ANSWER` propagation in `_search_nasdaq`.
- Gate `sync.py` `backfilled_from` advancement on upserted rows > 0, align `TwelveDataEquitySource` bar coverage lookups in `planner.py`, mark `hkma_fx`/`hkma_hibor` as `has_history=False`, and honor `SourceInfo.max_sessions_behind` in `quality.check_db`.
- Emit `None` instead of synthetic `0.0` volumes and distinguish `ProviderNoDataError` from `ProviderSchemaError` via `RowAudit` in `boerse_frankfurt`, `athex`, `aix`, `alphavantage`, and `twelvedata`.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.12.2; stored SQLite schema and data are unchanged.

## [0.12.2] - 2026-12-23

### Changed

- Build, smoke-test and promote the container image inside the release run, so the recorded release run is the one that produced the published digest.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.12.0 and 0.12.1; stored data is unchanged.

## [0.12.1] - 2026-12-22

### Fixed

- Keep syncing Bank of England curves in January, when the history archive can still end at last year while the current-month file already holds the new one.
- Reject CME Term SOFR fixings whose `term` is blank or not text instead of storing them under a malformed series name.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.12.0; stored data is unchanged.

## [0.12.0] - 2026-12-22

### Changed

- Label yields as `unit: "decimal_fraction"` in `eod_get_yield_curve` (previously `yield_pct`; values are unchanged) and give built-in rate and index instruments the matching `price_unit`.
- Resolve FX by newest observation, then provider policy, then directness, so `fx_rate` can now name a cross such as `ecb (via EUR)` where it returned an older direct pair.

### Added

- Add `eod-data status` and per-source freshness in `eod_status`, whose `status` becomes `degraded` when a source is overdue.
- Add `eod_market_data.sync` (`run_sync`, `source_status`), used by both the CLI and the MCP server.
- Backfill every source that serves history (yields, volatility indices, energy), not only FX; Bank of England history starts in 2016.
- Add `unit` to point and curve responses, `order="desc"` to `eod_get_series` and `eod_get_points`, any currency pair in `eod_get_points`, and plain-English names that keep the tenor (`US 10Y`, `eur swap 10y`) in `eod_get`.
- Return candidates, an unanswered venue, or a missing close from `eod_get` live lookups instead of `not_tracked`.
- Add checks for FX divergence between providers and implausible daily yield moves.
- Add `ProviderNoDataError` (a `ProviderSchemaError`) for providers that have not published yet.

### Fixed

- Return the newest available FX rate instead of a lagging provider's direct pair, and make `fx_rate` always equal the last `fx_series` point.
- Keep every other source's data when one source fails in `eod-data sync`, and later days when one daily file is missing.
- Stop counting unpublished data as a sync failure.
- Follow each publisher's own calendar for series without a venue, so US holidays no longer leave permanent gaps.
- Load US EIA spot prices again by identifying the client with a project URL.
- Keep Bank of England and Japanese MoF curve days across a month boundary.
- Add a regular and a special dividend on the same ex-date together instead of keeping only one, and reject conflicting same-day actions.
- Finish name lookups within about 8 seconds when a venue hangs, and name the venue.
- Honour `on` for every `eod_get` query, including instruments, curves, and names such as `usdjpy`.
- Return the newest published day from live lookups of sources that list it first, such as US Treasury.
- Report unreadable provider values as a format change, and never read a JSON boolean as a rate.
- Place Bank of England spreadsheet values by cell reference, so a blank cell cannot shift a maturity.

### Upgrade

- Action required: none. The first server sync after the upgrade downloads up to 5 years of history once.
- Rollback: compatible with 0.11.1. The new `source_health` table is additive and ignored by older releases.

## [0.11.1] - 2026-12-11

### Changed
- Declare `artifact_source = "public"` and `eod-market-data` image in publication metadata for automated digest pinning.

### Upgrade
- Action required: None.
- Rollback: Compatible with 0.11.0 (no runtime or schema changes).

## [0.11.0] - 2026-12-11

### Changed
- Persist all 27 Bank of Canada `FX_RATES_DAILY` pairs when requested via wildcard/macro preset, expand IMF SDR currency mappings (including `BWP`), and seed default `source_policy("fx_rate") = ["ecb", "boc", "hkma", "bis", "imf_fx"]` in the macro preset.
- Restrict `BackgroundMacroSync` initial 5-year backfill (`initial_lookback_days=1825`) to bulk FX sources (preserving 14-day incremental lookback for routine syncs and `venue_date` sources).

### Added
- Stdlib zero-dependency official bulk FX sources: `EcbExrSource` (ECB SDMX 29 EUR/XXX pairs) and `BisFxSource` (BIS `WS_XRU` 48 daily USD/XXX pairs).
- Deterministic single-hop pivot triangulation (provider-policy-first across `CAD`/`USD`/`HKD`/`XDR`/`EUR`) and `RMB -> CNY` lookup alias (keeping `CNH` distinct) in `ReadStore.fx_rate()`, plus `ReadStore.fx_series()` / `QueryService.get_fx_series()`.
- Opt-in atomic `:ro` FX export writer (`--export-dir` / `EOD_EXPORT_DIR`) publishing `fx-rates.json` (`fx-rates/1`) and `fx-history.json` (`fx-history/1`) after each `BackgroundMacroSync` cycle.

### Upgrade
- Action required: None (`EOD_EXPORT_DIR` / `--export-dir` is optional).
- Rollback: Compatible with 0.10.0 (additive SQLite points and optional export files; no schema changes).

## [0.10.0] - 2026-12-02

### Added

- **Alpha Vantage, Twelve Data Equity, ATHEX, and AIX Official Sources:**
  - `AlphaVantageSource` & `parse_alphavantage_daily` (`alphavantage`): instance-scoped rate-limited `TIME_SERIES_DAILY` source with secret-redacted URLs and explicit `ProviderRateLimitError` on quota/throttle notices.
  - `TwelveDataEquitySource` (`twelvedata_equity`): instance-scoped rate-limited daily equity/ETF `PullSource` using `parse_twelvedata_bars` and secret redaction.
  - `AthexSource` & `parse_athex_chart_api` (`athex`): official Athens Exchange (`athens.euronext.com`) latest-session closing-print source (`GA` -> `XATH`).
  - `AixSource` & `parse_aix_historical` (`aix`): official Astana International Exchange (`data-feed.aix.kz`) daily historical OHLCV source (`KX` -> `AIXK`), allowlisted in `ALLOWED_EGRESS_HOSTS`.
  - Wired all four into `eod_market_data.cli._builtin_source` and extended `symbology.BLOOMBERG_EXCH_TO_MIC` with `GA` (`XATH`) and `KX` (`AIXK`).

### Upgrade

- Action required: None (additive minor release; zero new dependencies).
- Rollback: compatible with `0.9.0`; no schema or wire changes.

## [0.9.0] - 2026-12-02

### Added

- **Official Börse Frankfurt & Xetra Source (`boerse_frankfurt`):**
  - Added `BoerseFrankfurtSource`, `parse_boerse_frankfurt_snapshot`, and `fetch_bf_data` in `eod_market_data.sources.boerse_frankfurt` supporting `XFRA` and `XETR` daily EOD history via public Deutsche Börse MDS WebSocket snapshots (`listTimeseries`) and signed REST bond master data (`master_data_bond`).
  - Equities/ETFs emit `Bar` records; bonds (`price_unit="pct_of_par"`) emit `Point(field="clean_price_pct")` records as clean percentages of par.
  - Added optional `frankfurt = ["websockets>=13,<18"]` extra (included in `[all]` and the container `Dockerfile`), keeping core `dependencies = []` zero-dependency.
  - Extended `ALLOWED_EGRESS_HOSTS` with `api.live.deutsche-boerse.com` and `live.deutsche-boerse.com`.
  - Extended `symbology.BLOOMBERG_EXCH_TO_MIC` and OpenFIGI ISIN resolution with `GY`/`GR` (`XETR`) and `GF` (`XFRA`) mapped to `boerse_frankfurt`.

### Upgrade

- Action required: None (additive minor release; install `eod-market-data[frankfurt]` when using Börse Frankfurt MDS history).
- Rollback: compatible with `0.8.1`; no schema or wire changes.

## [0.8.1] - 2026-12-02

### Fixed

- Add `cdn-api.cboe.com`, `data-api.ecb.europa.eu`, `athens.euronext.com`, `money.tmx.com`, and `www.stoxx.com` to `ALLOWED_EGRESS_HOSTS` so Cboe redirects and official European/TMX feeds pass egress validation.
- Include the `[centralbank]` extra in the container `Dockerfile` so live `ecb` FX lookups (e.g. `EUR/USD`) work out of the box in `eod-data-mcp`.
- Add direct Nasdaq quote-info fallback in `symbology._search_nasdaq` and exact-ticker disambiguation in `_live_fetch_candidate` so US ticker lookups (e.g. `AAPL`) resolve reliably without persisting to SQLite.

### Upgrade

- Action required: None.
- Rollback: compatible with `0.8.0`; no schema or wire changes.

## [0.8.0] - 2026-12-02

### Security

- **Hardened HTTP egress transport (`sources/base.py`):** Enforced an explicit HTTPS host allowlist (`ALLOWED_EGRESS_HOSTS`), validated redirect targets (blocking cross-host SSRF redirects), and bounded streaming + gzip response reads (`MAX_HTTP_RESPONSE_BYTES = 64 MiB`) across both `http_get_bytes` and `http_post_json_bytes`.

### Added

- **Standalone `eod-data-mcp` server (`mcp_app.py` + `Dockerfile`):**
  - Supports `--transport stdio` and `--transport http` (FastMCP Streamable HTTP with `GET /health`, strict `Host`/`Origin` validation, constant-time `EOD_MCP_BEARER` auth, 1 MiB inbound body cap, and `asyncio.to_thread` offload).
  - Adds `eod_status` health/summary tool (12 read-only MCP tools total).
  - Optional `--allow-live-fetch` uses a bounded, **non-enumerable** in-memory TTL cache (never mutates SQLite `instruments`, preventing cross-caller query leakage).
  - Optional periodic `BackgroundMacroSync` (`EOD_MACRO_SYNC_INTERVAL_S`) to keep the public `macro` preset fresh automatically.

### Upgrade

- Action required: None (core `dependencies = []` unchanged; `[mcp]` extra now installs `fastmcp>=2.10` and `uvicorn>=0.30`).
- Rollback: Pin `eod-market-data==0.7.0`.

## [0.7.0] - 2026-12-02

### Added

- **Unified Local Search & Smart Lookup (`ReadStore.search`, `QueryService.search`, `QueryService.get`):**
  - Tokenized, wildcard-escaped local search across `instruments`, `identifiers`, and `eod_points` with friendly descriptions for sovereign curves, swaps, SOFR, HIBOR, and FX.
  - Mounted `eod_search` and `eod_get` in `mcp_server.register()` (11 read-only MCP tools total).
- **Official-Venue Symbology Resolver (`eod_market_data.symbology.resolve`):**
  - Resolves plain-English names, tickers, ISINs, and macro/commodity aliases (`"LVMH"`, `"Apple"`, `"IE00BK5BQT80"`, `"US 10Y"`, `"Brent"`, `"EUR swap"`) using official venues only (built-in macro catalog, Euronext `searchJSON` filtered to `EURONEXT_MICS`, Nasdaq autocomplete, LSE `nrdp/v1`, and OpenFIGI `/v3/mapping` for ISIN fan-out).
- **DB-Backed Subscriptions & Zero-Code CLI UX:**
  - `eod-data init --db market.db --preset macro`: seeds core macro/rates/swaps/FX/energy/volatility subscriptions directly into SQLite (`instruments.meta_json`) with no config file required.
  - `eod-data sync --db market.db`: `--config` is now optional; syncs everything tracked in the DB automatically.
  - `eod-data search`, `eod-data track` (human-friendly `--currency` and numbered `--pick` selection), and `eod-data get` (local-first `<1 ms` with automatic official-source fetch + track when uniquely resolved).

### Upgrade

- Action required: None (100% additive minor release; zero schema bump; zero new dependencies).
- Rollback: Pin `eod-market-data==0.6.1`.

## [0.6.1] - 2026-12-02

### Added

- **Twelve Data 17:00 NY Spot Precious Metals (`twelvedata_spot`):** Ported the validated 16:00–17:00 `America/New_York` `XAU/USD` (and `XAG/USD`) spot metals `PullSource` (`TwelveDataSpotSource`, `parse_twelvedata_spot_metal`) into SQLite `MarketDB` + CLI `eod-data sync` with strict `meta` validation, 17:05 NY completion guard, and 35-day chunking.

### Upgrade

- Action required: None (additive patch release).
- Rollback: Pin `eod-market-data==0.6.0`.

## [0.6.0] - 2026-12-02

### Added

- **Official Commodity Spot, Futures & Index Sources (zero-key stdlib):**
  - **US EIA Daily Spot Energy (`eia_spot`):** Official daily USD **WTI Crude (`WTI`/`RWTC`)**, **Brent Crude (`BRENT`/`RBRTE`)**, and **Henry Hub Natural Gas (`HENRY_HUB`/`RNGWHHD`)** via stdlib HTML table parser.
  - **China Commodity Futures (`shfe`, `ine`, `zce`):** Official daily bulk settlement + OHLCV for SHFE (Gold `au`, Silver `ag`, Copper `cu`, Aluminum `al`, Zinc `zn`, Nickel `ni`, Steel, Rubber), INE (Crude Oil `sc`, Low-Sulfur Fuel Oil, Copper `bc`), and ZCE (Cotton, Sugar, PTA, Methanol, Rapeseed Oil).
  - **World Bank Pink Sheet (`worldbank_cmo`):** Dynamic current-year XLSX discovery + sparse column-letter-aware stdlib XML parser covering 70+ global monthly commodity benchmarks (Brent, WTI, Gold, Silver, Copper, Iron Ore, Wheat, Corn, Coffee, Cocoa, etc.).
  - **Bank of Canada BCPI (`boc_bcpi`):** Extended `BankOfCanadaSource(mode="bcpi")` for weekly BCPI Total, Ex-Energy, Energy, Metals & Minerals, Forestry, Agriculture, and Fisheries commodity indices.

### Upgrade

- Action required: None (100% additive minor release; zero new dependencies).
- Rollback: Pin `eod-market-data==0.5.0`.

## [0.5.0] - 2026-12-02

### Added

- **Official Swap, OIS, Money Market & Sovereign Curve Sources (zero-key stdlib):**
  - **DTCC CFTC SDR Swaps (`dtcc_sdr`):** Daily spot-starting par IRS swap curves (median fixed rate, 1Y–30Y) across USD, EUR, GBP, CHF, JPY, CAD, AUD, SEK, etc. from official CFTC cumulative SDR ZIP archives.
  - **CME Term SOFR (`cme_sofr`):** Official 1M/3M/6M/1Y Term SOFR + 30d/90d/180d compounded SOFR averages.
  - **Bank of England OIS & Gilt Curves (`boe_ois`, `boe_gilts`, `boe_gilts_real`):** Official GBP SONIA OIS swap curve, Gilt nominal, and Gilt real daily XLSX curves parsed with zero-dep stdlib `zipfile` + `xml.etree.ElementTree`.
  - **US Treasury Real (TIPS) & T-Bills (`treasury_real`, `treasury_bills`):** Extended `TreasurySource(mode="par"|"real"|"bills")` for 5Y–30Y TIPS real yields and 4W–52W T-bill coupon-equivalent yields.
  - **Japan MoF JGB (`mof_jgb`):** Official 1Y–40Y Japanese Government Bond daily yield curve CSV.
  - **HKMA (`hkma_hibor`, `hkma_fx`):** Official daily HIBOR fixings (ON–12M) and HKMA daily FX rates.
  - **Riksbank SWESTR (`swestr`)** & **IMF SDR FX (`imf_fx`)**: Official SEK overnight reference rate and IMF multi-currency SDR rates.
- **Official Exchange & Volatility Expansion:**
  - **TMX Canada (`tmx`):** Official Toronto Stock Exchange (`XTSE`) GraphQL historical OHLCV bars.
  - **SGX Singapore (`sgx`):** Official `XSES` completed-session stock/REIT/ETF closes.
  - **ASX Australia (`asx`):** Official `XASX` completed-session equity/ETF closes with optional ISIN check.
  - **Cboe Volatility (`cboe`):** Added `VIX3M`, `RVX`, `OVX` (Oil Vol), and `GVZ` (Gold Vol).

### Upgrade

- Action required: None (100% additive minor release; zero new dependencies).
- Rollback: Pin `eod-market-data==0.4.0`.

## [0.4.0] - 2026-12-02

### Changed

- **Point-aware incremental planning (`plan_tasks`):** Checks `eod_points` across all `POINT_FIELDS` (including `treasury`, `nyfed`, `boc`, `boc_yields`, `centralbank`, and Euronext bonds) so repeat syncs emit 0 HTTP tasks when already up to date.
- **HTTP `gzip` compression (`http_get_bytes`):** Sends `Accept-Encoding: gzip` and transparently decompresses gzipped responses (e.g. HKEX Daily Quotations 25.5 MB → 4.0 MB).
- **`ReadStore` single-connection reuse & $O(1)$ `latest()`:** Reuses a single SQLite connection inside `series()`, `latest()`, `fx_rate()`, and batch queries, and uses `MAX(trade_date)` index lookup in `latest()`.

### Added

- **Parallel source fetching in `eod-data sync`:** Added `--workers` (default `0` = auto up to 6 concurrent source workers, `1` = sequential) with serialized main-thread SQLite ingestion, cutting multi-source sync latency ~3.5x while preserving per-source rate limits.
- **Batch MCP & `QueryService` endpoints + `eod_get_points`:**
  - `QueryService.get_latest_batch(instrument_ids)` and `ReadStore.latest_batch()` (single SQLite connection).
  - `QueryService.get_fx_rates(pairs, on)` and `ReadStore.fx_rates_batch()` (single SQLite connection).
  - Mounted `eod_get_latest_batch`, `eod_get_fx_rates`, and `eod_get_points` in `mcp_server.register()` (9 read-only tools total).

### Upgrade

- Action required: None (additive minor release; zero new dependencies).
- Rollback: Pin `eod-market-data==0.3.1`.

## [0.3.1] - 2026-12-02

### Fixed

- **LSE (`LseSource`):** Migrated from retired `api.londonstockexchange.com` to `apidata.londonstockexchange.com` (`nrdp/v1`, `rdp/v1/ric`, `rdp/v1/pricing`) with OHLCV extraction and strict identity/GBX validation (`parse_lse_apidata`).
- **US Treasury (`TreasurySource`):** Updated CSV archive URL to `daily-treasury-rate-archives/par-yield-curve-rates-{year}.csv` and added `"1.5 Month"` column alias.
- **HKEX Futures (`HkexFuturesSource`):** Parse the `Trading Day of the Exchange` column (last date in report header) instead of `Prev. Trading Day of the Exchange`.
- **Quality checks (`check_db`):** Recognize point-based instruments (`eod_points` for bonds/rates/FX) instead of emitting false `empty_instrument` warnings.
- **Top-level API:** Re-export `QueryService` from `eod_market_data`.

### Upgrade

- Action required: None (drop-in patch release).
- Rollback: Pin `eod-market-data==0.3.0`.

## [0.3.0] - 2026-12-02

### Added

- **Official Bonds, Rates, FX, & Volatility sources (zero-key stdlib):**
  - **Euronext Bonds:** `EuronextSource` supports `price_unit="pct_of_par"`, writing official clean prices (`clean_price_pct`) into `eod_points`.
  - **NY Fed Reference Rates (`nyfed`):** Official `SOFR`, `EFFR`, `OBFR`, `BGCR`, `TGCR` JSON source.
  - **Bank of Canada Valet (`boc`, `boc_yields`):** Official 26-currency daily FX and CAD sovereign bond yields.
  - **Generic `CentralBankSeriesSource` (`centralbank`):** Supports any `centralbank-data` FX or sovereign yield series (ECB YC, BoE, Bundesbank, SNB, Riksbank, Norges Bank, BIS).
  - **Cboe Volatility Indices (`cboe`):** Official `VIX`, `VXN`, `SKEW`, `VVIX` daily history CSV.
- **Official Bulk Global Exchange Sources (Stocks & Futures, `venue_date`):**
  - **India UDiFF BhavCopy (`nse_cm`, `bse_cm`, `nse_fo`):** Single SEBI UDiFF parser covering NSE equities, BSE equities, and NSE F&O futures.
  - **B3 Brazil (`b3`):** Official COTAHIST daily fixed-width ZIP bulk source.
  - **Taiwan (`twse`, `taifex`):** Official TWSE equities bulk CSV and TAIFEX daily futures CSV.
  - **HKEX Derivatives (`hkex_futures`):** Official `XHKF` Daily Market Report (`hsif`, `hhif`, `htif` settlement + day-session OHLCV).

### Upgrade

- Action required: None (100% additive; core `dependencies = []` unchanged).
- Rollback: Pin `eod-market-data==0.2.2`.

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
