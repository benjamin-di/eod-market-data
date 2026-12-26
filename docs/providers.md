# Market data providers

[Listed securities](#listed-securities) · [Rates and swaps](#rates-and-swaps) ·
[Foreign exchange](#foreign-exchange) · [Indices and commodities](#indices-and-commodities) ·
[Futures](#futures)

Use the **source ID** as a key in an instrument's `sources` mapping. Each
**example value** is the JSON to put after that key. The CLI
search alias `US 10Y` corresponds to this entry in the `instruments` array.

```json
{
  "instrument_id": "UST_PAR:10Y", "kind": "rate",
  "currency": "USD", "price_unit": "yield_pct",
  "sources": {"treasury": "UST_PAR"}
}
```

Here `treasury` selects the feed, `UST_PAR` names the curve and `UST_PAR:10Y`
identifies one stored maturity. Only some configuration symbols are CLI
aliases. Replace the sample listings and expiries with ones valid for your
dates. See the [sample configuration](../examples/universe.json) and
[batch planning guide](storage.md#plan-a-batch).

- **Access** uses the core package without a key unless a row names an extra
  or a keyed service. Set `ALPHAVANTAGE_API_KEY` for Alpha Vantage and
  `TWELVEDATA_API_KEY` for all three Twelve Data feeds. Plan limits apply.
  JSON works in core. YAML needs `[yaml]`. Add `[calendars]` for supported
  exchange holidays. Check provider terms before redistributing data.
- **History** describes what the adapter can request. A range depends on
  publisher coverage. A dated file covers one session and must still be
  available. A latest quote cannot fill older gaps. Daily means trading
  or publication days. Some publishers release daily values in batches.
  Automatic backfill skips the listed securities and futures below.
  Request older dates explicitly where the feed supports them.
- **Storage** uses the source ID as the provider except where indicated.
  See [storage and units](storage.md) for how to read bars and points.

## Listed securities

Prices are daily, in the listing's currency per share or unit, and unadjusted
unless marked split-adjusted. Set the instrument's `mic` to the venue code.
For Euronext and Frankfurt bonds, set `price_unit` to `pct_of_par` to store
clean prices as percentages of face value (99.5 means 99.5% of par).

### Americas

| Source ID | Market and instruments | Example value | History and limits |
| --- | --- | --- | --- |
| `nasdaq` | US Nasdaq and NYSE shares (`XNAS`, `XNYS`) | `"ACME"` | Date range, split-adjusted. Uses the stocks endpoint. |
| `tmx` | Canada, Toronto Stock Exchange (`XTSE`) shares | `"SYN"` | Date range. Combines observations by completed session. |
| `b3` | Brazil, B3 (`BVMF`) spot and fractional lots | `"ACME3"` | Dated COTAHIST file. Applies the quotation factor. A configured `isin` requires a spot match. |

### Europe

| Source ID | Market and instruments | Example value | History and limits |
| --- | --- | --- | --- |
| `lse` | UK, London Stock Exchange (`XLON`) listings | `{"symbol":"DEMO", "isin":"GB0000000002", "sedol":"0000001", "segment":"SET1", "quote_unit":"GBX"}` | Latest official close only. ISIN, SEDOL and segment must match. Set `quote_unit` to GBX to convert pence to GBP. |
| `euronext` | Euronext shares and bonds in France, the Netherlands, Belgium, Portugal, Italy, Ireland, Norway and Greece | `"FR0000000003-XPAR"` | Date range by ISIN and venue. Accepted codes are `XPAR`, `XAMS`, `XBRU`, `XLIS`, `XMIL`, `XDUB`, `XOSL`, `XATH`. Some listings have empty histories. |
| `boerse_frankfurt` | Germany, Frankfurt (`XFRA`) and Xetra (`XETR`) shares, ETFs and bonds | `"DE0000000001"` | Date range by ISIN. Requires `[frankfurt]` for WebSocket history. Defaults to Frankfurt. |
| `athex` | Greece, Athens Exchange (`XATH`) shares | `"SYN"` | Latest chart only. Uses the last tick per day, without volume. |

### Asia and Australia

| Source ID | Market and instruments | Example value | History and limits |
| --- | --- | --- | --- |
| `aix` | Kazakhstan, Astana International Exchange (`AIXK`) securities | `"SYN"` | Date range by security code. Only rows with a positive close qualify. |
| `nse_cm` | India, NSE (`XNSE`) cash equities | `"ACME"` | Dated UDiFF BhavCopy. Prefers the EQ series and requires an exact match if `isin` is set. |
| `bse_cm` | India, BSE (`XBOM`) cash equities | `"ACME"` | Dated UDiFF BhavCopy. Use the ticker or specify `isin` for strict matching. |
| `hkex` | HKEX (`XHKG`) listed securities | `"00001"` | Dated Daily Quotations by numeric code. Checks currency and optional `hkex_name`. No opening price. |
| `twse` | Taiwan Stock Exchange (`XTAI`) shares | `"9999"` | Latest `STOCK_DAY_ALL` file only. Its date must match the requested session. |
| `sgx` | Singapore Exchange (`XSES`) shares, REITs and ETFs | `"SYN"` | Prior close only. The quoted trading date must match the requested session. |
| `asx` | Australian Securities Exchange (`XASX`) shares and ETFs | `"SYN"` | Prior close only. The adapter assigns the requested end date without verifying the quote date. Avoid historical requests. Optional `isin` check. |

### Multiple markets

| Source ID | Service and instruments | Example value | History and limits |
| --- | --- | --- | --- |
| `alphavantage` | Alpha Vantage daily equities | `"SYN"` | Key required. Filters the returned history to the requested dates. `outputsize` defaults to `compact`. |
| `twelvedata_equity` | Twelve Data shares and ETFs | `"SYN"` | Key required. Split-adjusted range, stored under `twelvedata`. Defaults to 100 rows (`outputsize`) and US listings (`country`). |
| `yfinance` | Yahoo Finance listings, splits and dividends | `{"symbol":"DEMO.L","quote_divisor":100}` | Requires `[yfinance]`. Split-adjusted weekday history by date range. With scaled prices, dividends require an explicit `dividend_divisor` and a currency. |

## Rates and swaps

Daily yields and rates use decimal fractions in `yield_pct` (0.04 means 4%).
Curve feeds return all available maturities together. The example value can
name a single maturity even when the adapter reads the whole curve.

### North America and international swaps

| Source ID | Instrument and example series | Example value | History and limits |
| --- | --- | --- | --- |
| `treasury` | US Treasury par yields, `UST_PAR:10Y` | `"UST_PAR"` | Annual files, 1 month to 30 years where available. |
| `treasury_real` | US inflation-protected Treasury yields, `UST_REAL:10Y` | `"UST_REAL"` | Annual files, 5 to 30 years. Stored under `treasury`. |
| `treasury_bills` | US Treasury bills, `UST_BILL:13W` | `"UST_BILL"` | Annual files, coupon-equivalent yields from 4 to 52 weeks. Stored under `treasury`. |
| `nyfed` | New York Fed overnight rates, `NYFED:SOFR` | `"SOFR"` | Range by effective date. Also accepts EFFR, OBFR, BGCR and TGCR. |
| `cme_sofr` | US CME Term SOFR, `CME_SOFR:3M` | `"3M"` | Recent feed only. Includes 1M, 3M, 6M and 1Y fixings and 30, 90 and 180-day averages when present. |
| `boc_yields` | Bank of Canada government benchmarks, `BOC_PAR:10Y` | `"10Y"` | Date range. Includes 2Y, 3Y, 5Y, 7Y, 10Y, long and real return bonds. Stored under `boc`. |
| `dtcc_sdr` | DTCC interest rate swaps by currency, `SWAP_USD:5Y` | `"USD"` | Dated CFTC report. The adapter computes a median fixed rate from at least three qualifying trades per currency and maturity by default. Selected maturities span 1–30 years. |

### Europe and Asia

All three Bank of England feeds store points under `boe_curves`. They read
the current month's workbook and skip archive workbooks starting before 2016.

| Source ID | Instrument and example series | Example value | History and limits |
| --- | --- | --- | --- |
| `boe_ois` | UK SONIA overnight index swaps, `BOE_OIS:5Y` | `"5Y"` | Daily spot curve. |
| `boe_gilts` | UK nominal gilts, `BOE_GILT_NOM:10Y` | `"10Y"` | Daily spot curve. |
| `boe_gilts_real` | UK real gilt yields, `BOE_GILT_REAL:10Y` | `"10Y"` | Daily spot curve. |
| `swestr` | Sweden, Riksbank overnight rate, `RIKSBANK:SWESTR` | `"SWESTR"` | Fetches from the start date and filters through the end date. One SEK rate. |
| `mof_jgb` | Japan Ministry of Finance government yields, `JGB:10Y` | `"10Y"` | Current and historical files, 1–40 years where available. |
| `hkma_hibor` | Hong Kong Monetary Authority, HKD interbank fixings, `HIBOR:3M` | `"3M"` | Monthly HKMA bulletin with daily values from overnight to 12 months. One page of up to 100 recent records. Stored under `hkma`. |
| `centralbank` | Multiple central banks, e.g. ECB AAA sovereign yields | `"ecb:YC:B.U2.EUR.4F.G_N_A.SV_C_YM.SR_10Y"` | Requires `[centralbank]`. Frequency and range vary by series. Stores the configured instrument ID under the key prefix, here `ecb`. |

For `centralbank`, the default `field` is `yield_pct` and the default multiplier
(`scale`) is 0.01. For FX, set `field` to `fx_rate` (default scale 1) and use the
pair as the instrument ID. Check the units of the chosen series.

## Foreign exchange

Each `fx_rate` is the amount of the second currency per unit of the first.
For example, `EUR/USD` is USD per euro.

| Source ID | Market and quote | Example value | Publication and history |
| --- | --- | --- | --- |
| `ecb` | Euro area, ECB reference rates per EUR | `"EUR/USD"` | Daily date range. `EUR/*` requests all quotes. Works in core. |
| `boc` | Bank of Canada, CAD per foreign currency | `"USD/CAD"` | Daily date range. `*/CAD` requests all quotes. |
| `hkma_fx` | Hong Kong Monetary Authority, HKD per foreign currency | `"USD/HKD"` | Monthly bulletin with daily rates. One page of up to 100 recent records. Stored under `hkma`. |
| `bis` | International, Bank for International Settlements rates per USD | `"USD/JPY"` | Weekly release of daily observations. Use `USD/*` for all quotes in a date range. |
| `imf_fx` | International, IMF special drawing rights per currency unit | `"USD/XDR"` | Daily values in the latest five-day table only. Limited to recognized currency names. |
| `twelvedata` | Global, Twelve Data currency pairs | `"EUR/USD"` | Key required. Daily closes by date range, requesting up to 5,000 rows in one call. |

## Indices and commodities

These feeds store unadjusted bars. Index levels are in points. Commodity
prices retain the publisher's units.

| Source ID | Market and instruments | Example value | Publication and history |
| --- | --- | --- | --- |
| `cboe` | US volatility and skew indices | `"VIX"` | Daily historical files. Also supports VIX3M, VXN, RVX, SKEW, VVIX, OVX and GVZ. |
| `boc_bcpi` | Canada, Bank of Canada commodity price indices | `"W.BCPI"` | Weekly date range. Returns the total (`BCPI:TOTAL`) and available subindices together under `boc`. |
| `eia_spot` | US EIA, WTI and Brent in USD/barrel, Henry Hub gas in USD per million BTU | `"WTI"` | Weekly release of daily prices from historical tables. Also accepts `BRENT` and `HENRY_HUB`. Only positive prices are stored. |
| `worldbank_cmo` | Global, World Bank Pink Sheet prices, e.g. Brent in USD/barrel | `"Crude oil, Brent"` | Monthly history dated at month-end. Use an exact column heading. Otherwise the first partial match wins. Units vary by column. |
| `twelvedata_spot` | Global, Twelve Data spot gold and silver in USD per troy ounce | `"XAU/USD"` | Key required. Silver uses `XAG/USD`. Reads hourly data in 35-day blocks and keeps the weekday 16:00–17:00 New York close from 17:05 local time. |

## Futures

Each feed reads a dated daily report for specific contracts. Use a separate
instrument per expiry. The unadjusted close is the settlement price, with
the regular close as fallback except on HKEX. Values are quoted prices or
index points before any contract multiplier.

| Source ID | Market and instruments | Example value | Contract limits |
| --- | --- | --- | --- |
| `hkex_futures` | HKEX Hang Seng index futures (`XHKF`) | `{"symbol":"DEC-26","product":"hsif"}` | Use the report month. Products are HSI (`hsif`, default), HSCEI (`hhif`) and Hang Seng TECH (`htif`). |
| `taifex` | Taiwan, index futures (`XTAF`) | `{"symbol":"TX","expiry":"202612"}` | Regular session only. Match the expiry column exactly. Other contracts include MTX. |
| `nse_fo` | India, NSE index and stock futures | `{"symbol":"ACME","expiry":"2026-12-29"}` | Match ticker and expiry date. The adapter accepts only IDF and STF futures. |
| `shfe` | China, Shanghai Futures Exchange metals and other commodities | `"AU2702"` | Product plus delivery month, e.g. gold in CNY/gram. |
| `ine` | China, Shanghai International Energy Exchange crude oil and metals | `"SC2702"` | Product plus delivery month, e.g. crude in CNY/barrel. |
| `zce` | China, Zhengzhou Commodity Exchange agricultural and industrial products | `"SR701"` | Match the report's contract code, e.g. sugar in CNY/tonne. |
