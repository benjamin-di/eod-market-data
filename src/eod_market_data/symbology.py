"""Official-venue-first symbology resolver, plain-English macro/commodity catalog, and preset builder (stdlib only)."""

from __future__ import annotations

import json
import re
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from .models import Instrument
from .sources.base import FetchTarget, http_get_bytes, http_post_json_bytes
from .sources.euronext import EURONEXT_MICS

_ISIN_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")

# Checked-in Bloomberg exchange code -> ISO 10383 MIC for officially supported venues only.
BLOOMBERG_EXCH_TO_MIC: dict[str, tuple[str, str]] = {
    "LN": ("XLON", "lse"),
    "FP": ("XPAR", "euronext"),
    "NA": ("XAMS", "euronext"),
    "BB": ("XBRU", "euronext"),
    "PL": ("XLIS", "euronext"),
    "IM": ("XMIL", "euronext"),
    "ID": ("XDUB", "euronext"),
    "NO": ("XOSL", "euronext"),
    "US": ("XNAS", "nasdaq"),
    "UQ": ("XNAS", "nasdaq"),
    "UN": ("XNYS", "nasdaq"),
    "HK": ("XHKG", "hkex"),
    "CN": ("XTSE", "tmx"),
    "CT": ("XTSE", "tmx"),
    "SP": ("XSES", "sgx"),
    "AU": ("XASX", "asx"),
    "IN": ("XNSE", "nse_cm"),
    "IB": ("XBOM", "bse_cm"),
    "BZ": ("BVMF", "b3"),
    "TT": ("XTAI", "twse"),
    "GY": ("XETR", "boerse_frankfurt"),
    "GR": ("XETR", "boerse_frankfurt"),
    "GF": ("XFRA", "boerse_frankfurt"),
    "GA": ("XATH", "athex"),
    "KX": ("AIXK", "aix"),
}

# Friendly descriptions for point-series prefixes in local search.
SERIES_PREFIX_DESCRIPTIONS: dict[str, str] = {
    "UST_PAR:": "US Treasury Par Yield Curve",
    "UST_REAL:": "US Treasury TIPS Real Yield Curve",
    "UST_BILL:": "US Treasury Bill Yield Curve",
    "NYFED:": "NY Fed Reference Rate (SOFR / EFFR / OBFR)",
    "CME_SOFR:": "CME Term SOFR / Compounded SOFR",
    "BOE_OIS:": "Bank of England GBP SONIA OIS Swap Curve",
    "BOE_GILT_NOM:": "Bank of England UK Gilt Nominal Yield Curve",
    "BOE_GILT_REAL:": "Bank of England UK Gilt Real Yield Curve",
    "SWAP_USD:": "USD Par Interest Rate Swap Curve (DTCC CFTC SDR)",
    "SWAP_EUR:": "EUR Par Interest Rate Swap Curve (DTCC CFTC SDR)",
    "SWAP_GBP:": "GBP Par Interest Rate Swap Curve (DTCC CFTC SDR)",
    "SWAP_CHF:": "CHF Par Interest Rate Swap Curve (DTCC CFTC SDR)",
    "SWAP_JPY:": "JPY Par Interest Rate Swap Curve (DTCC CFTC SDR)",
    "JGB:": "Japan Ministry of Finance JGB Yield Curve",
    "HIBOR:": "HKMA HIBOR Interbank Offered Rate",
    "BOC_PAR:": "Bank of Canada CAD Sovereign Bond Yield Curve",
    "ECB_AAA:": "ECB Euro Area AAA Sovereign Yield Curve",
    "RIKSBANK:": "Sveriges Riksbank SWESTR Overnight Rate",
}


@dataclass(frozen=True)
class Candidate:
    """Resolved market instrument candidate with official source mapping."""

    instrument_id: str
    name: str
    kind: str
    currency: str
    mic: str | None
    isin: str | None = None
    ticker: str = ""
    price_unit: str = "currency"
    fetchable_by: tuple[str, ...] = ()
    sources: dict[str, Any] = field(default_factory=dict)
    aliases: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "instrument_id": self.instrument_id,
            "name": self.name,
            "kind": self.kind,
            "currency": self.currency,
            "mic": self.mic,
            "isin": self.isin,
            "ticker": self.ticker,
            "price_unit": self.price_unit,
            "fetchable_by": list(self.fetchable_by),
            "sources": self.sources,
        }

    def to_instrument(self) -> Instrument:
        meta: dict[str, Any] = {"tracked": True, "sources": self.sources}
        if self.isin:
            meta["isin"] = self.isin
        if self.ticker:
            meta["ticker"] = self.ticker
        return Instrument(
            instrument_id=self.instrument_id,
            kind=self.kind,
            price_unit=self.price_unit,
            currency=self.currency,
            mic=self.mic,
            name=self.name,
            meta=meta,
        )


# Built-in macro, rates, FX, volatility, and commodity catalog (zero network lookup required).
BUILTIN_CATALOG: tuple[Candidate, ...] = (
    Candidate(
        "UST_PAR:10Y",
        "US Treasury 10Y Par Yield Curve (1M-30Y)",
        "rate",
        "USD",
        None,
        ticker="UST_PAR",
        fetchable_by=("treasury",),
        sources={"treasury": "UST_PAR"},
        aliases=("us 10y", "us treasury", "treasury", "ust", "us yield curve", "10y treasury"),
    ),
    Candidate(
        "UST_REAL:10Y",
        "US Treasury 10Y TIPS Real Yield Curve (5Y-30Y)",
        "rate",
        "USD",
        None,
        ticker="UST_REAL",
        fetchable_by=("treasury_real",),
        sources={"treasury_real": "UST_REAL"},
        aliases=("tips", "us real yield", "real yield", "ust real"),
    ),
    Candidate(
        "NYFED:SOFR",
        "NY Fed Secured Overnight Financing Rate (SOFR)",
        "rate",
        "USD",
        None,
        ticker="SOFR",
        fetchable_by=("nyfed",),
        sources={"nyfed": "SOFR"},
        aliases=("sofr", "nyfed sofr", "usd overnight"),
    ),
    Candidate(
        "CME_SOFR:3M",
        "CME Term SOFR (1M/3M/6M/1Y)",
        "rate",
        "USD",
        None,
        ticker="3M",
        fetchable_by=("cme_sofr",),
        sources={"cme_sofr": "3M"},
        aliases=("term sofr", "cme sofr", "3m sofr"),
    ),
    Candidate(
        "SWAP_USD:5Y",
        "USD Par Interest Rate Swap Curve (DTCC SDR 2Y-30Y)",
        "rate",
        "USD",
        None,
        ticker="USD",
        fetchable_by=("dtcc_sdr",),
        sources={"dtcc_sdr": "USD"},
        aliases=("usd swap", "usd irs", "us swap", "usd 5y swap", "usd 10y swap"),
    ),
    Candidate(
        "SWAP_EUR:5Y",
        "EUR Par Interest Rate Swap Curve (DTCC SDR 2Y-30Y)",
        "rate",
        "EUR",
        None,
        ticker="EUR",
        fetchable_by=("dtcc_sdr",),
        sources={"dtcc_sdr": "EUR"},
        aliases=("eur swap", "eur irs", "euro swap", "eur 5y swap", "eur 10y swap"),
    ),
    Candidate(
        "SWAP_GBP:5Y",
        "GBP Par Interest Rate Swap Curve (DTCC SDR 2Y-30Y)",
        "rate",
        "GBP",
        None,
        ticker="GBP",
        fetchable_by=("dtcc_sdr",),
        sources={"dtcc_sdr": "GBP"},
        aliases=("gbp swap", "gbp irs", "uk swap"),
    ),
    Candidate(
        "BOE_OIS:5Y",
        "Bank of England GBP SONIA OIS Swap Curve",
        "rate",
        "GBP",
        None,
        ticker="5Y",
        fetchable_by=("boe_ois",),
        sources={"boe_ois": "5Y"},
        aliases=("sonia", "boe ois", "gbp ois", "uk ois"),
    ),
    Candidate(
        "JGB:10Y",
        "Japan MoF Government Bond Yield Curve (1Y-40Y)",
        "rate",
        "JPY",
        None,
        ticker="10Y",
        fetchable_by=("mof_jgb",),
        sources={"mof_jgb": "10Y"},
        aliases=("jgb", "japan 10y", "japan yield", "jpy yield"),
    ),
    Candidate(
        "BOC_PAR:10Y",
        "Bank of Canada CAD Sovereign Bond Yield Curve",
        "rate",
        "CAD",
        None,
        ticker="10Y",
        fetchable_by=("boc_yields",),
        sources={"boc_yields": "10Y"},
        aliases=("canada 10y", "cad yield", "boc yield"),
    ),
    Candidate(
        "HIBOR:3M",
        "HKMA HIBOR Fixings (ON-12M)",
        "rate",
        "HKD",
        None,
        ticker="3M",
        fetchable_by=("hkma_hibor",),
        sources={"hkma_hibor": "3M"},
        aliases=("hibor", "hkd hibor", "3m hibor"),
    ),
    Candidate(
        "FX:EUR/USD",
        "ECB Official Daily FX Reference Rates (EUR/XXX)",
        "fx",
        "USD",
        None,
        ticker="EUR/USD",
        fetchable_by=("ecb",),
        sources={"ecb": "EUR/*"},
        aliases=("eurusd", "eur/usd", "euro dollar", "ecb fx", "ecb"),
    ),
    Candidate(
        "FX:USD/CAD",
        "Bank of Canada Official Daily FX Rates (XXX/CAD)",
        "fx",
        "CAD",
        None,
        ticker="USD/CAD",
        fetchable_by=("boc",),
        sources={"boc": "*/CAD"},
        aliases=("usdcad", "usd/cad", "boc fx"),
    ),
    Candidate(
        "FX:USD/JPY",
        "BIS WS_XRU Official Daily FX Rates (USD/XXX)",
        "fx",
        "JPY",
        None,
        ticker="USD/JPY",
        fetchable_by=("bis",),
        sources={"bis": "USD/*"},
        aliases=("usdjpy", "usd/jpy", "bis fx", "bis"),
    ),
    Candidate(
        "FX:USD/XDR",
        "IMF SDR Representative Daily FX Rates (XXX/XDR)",
        "fx",
        "XDR",
        None,
        ticker="USD/XDR",
        fetchable_by=("imf_fx",),
        sources={"imf_fx": "*/XDR"},
        aliases=("usdxdr", "usd/xdr", "imf fx", "imf sdr", "sdr"),
    ),
    Candidate(
        "IDX:VIX",
        "Cboe Volatility Index (VIX)",
        "index",
        "USD",
        None,
        ticker="VIX",
        fetchable_by=("cboe",),
        sources={"cboe": "VIX"},
        aliases=("vix", "volatility", "cboe vix"),
    ),
    Candidate(
        "IDX:OVX",
        "Cboe Crude Oil Volatility Index (OVX)",
        "index",
        "USD",
        None,
        ticker="OVX",
        fetchable_by=("cboe",),
        sources={"cboe": "OVX"},
        aliases=("ovx", "oil volatility", "oil vol"),
    ),
    Candidate(
        "IDX:GVZ",
        "Cboe Gold Volatility Index (GVZ)",
        "index",
        "USD",
        None,
        ticker="GVZ",
        fetchable_by=("cboe",),
        sources={"cboe": "GVZ"},
        aliases=("gvz", "gold volatility", "gold vol"),
    ),
    Candidate(
        "CMD:WTI",
        "WTI Crude Oil Daily Spot Price (US EIA)",
        "commodity",
        "USD",
        None,
        ticker="WTI",
        fetchable_by=("eia_spot",),
        sources={"eia_spot": "WTI"},
        aliases=("wti", "crude oil", "oil", "us oil", "eia wti"),
    ),
    Candidate(
        "CMD:BRENT",
        "Brent Crude Oil Daily Spot Price (US EIA)",
        "commodity",
        "USD",
        None,
        ticker="BRENT",
        fetchable_by=("eia_spot",),
        sources={"eia_spot": "BRENT"},
        aliases=("brent", "brent oil", "crude oil", "oil", "eia brent"),
    ),
    Candidate(
        "CMD:HENRY_HUB",
        "Henry Hub Natural Gas Daily Spot Price (US EIA)",
        "commodity",
        "USD",
        None,
        ticker="HENRY_HUB",
        fetchable_by=("eia_spot",),
        sources={"eia_spot": "HENRY_HUB"},
        aliases=("henry hub", "natural gas", "natgas", "gas"),
    ),
    Candidate(
        "CMD:GOLD",
        "Gold Monthly Benchmark (World Bank Pink Sheet)",
        "commodity",
        "USD",
        None,
        ticker="Gold",
        fetchable_by=("worldbank_cmo",),
        sources={"worldbank_cmo": "Gold"},
        aliases=("gold", "xau", "gold benchmark", "worldbank gold"),
    ),
    Candidate(
        "CMD:COPPER",
        "Copper Monthly Benchmark (World Bank Pink Sheet)",
        "commodity",
        "USD",
        None,
        ticker="Copper",
        fetchable_by=("worldbank_cmo",),
        sources={"worldbank_cmo": "Copper"},
        aliases=("copper", "worldbank copper"),
    ),
    Candidate(
        "BCPI:TOTAL",
        "Bank of Canada Weekly Commodity Price Index (BCPI)",
        "index",
        "USD",
        None,
        ticker="W.BCPI",
        fetchable_by=("boc_bcpi",),
        sources={"boc_bcpi": "W.BCPI"},
        aliases=("bcpi", "commodity index", "boc commodity"),
    ),
)

DEFAULT_FX_SOURCE_POLICY: tuple[str, ...] = ("ecb", "boc", "hkma", "bis", "imf_fx")

MACRO_PRESET_IDS: tuple[str, ...] = (
    "UST_PAR:10Y",
    "UST_REAL:10Y",
    "NYFED:SOFR",
    "CME_SOFR:3M",
    "SWAP_USD:5Y",
    "SWAP_EUR:5Y",
    "BOE_OIS:5Y",
    "JGB:10Y",
    "BOC_PAR:10Y",
    "FX:EUR/USD",
    "FX:USD/CAD",
    "FX:USD/JPY",
    "FX:USD/XDR",
    "IDX:VIX",
    "IDX:OVX",
    "IDX:GVZ",
    "CMD:WTI",
    "CMD:BRENT",
    "CMD:HENRY_HUB",
)


def macro_preset_candidates() -> tuple[Candidate, ...]:
    """Return the built-in zero-key macro/rates/FX/energy/volatility preset candidates."""
    by_id = {c.instrument_id: c for c in BUILTIN_CATALOG}
    return tuple(by_id[iid] for iid in MACRO_PRESET_IDS if iid in by_id)


def targets_from_instruments(instruments: list[Instrument]) -> dict[str, tuple[FetchTarget, ...]]:
    """Build `targets_by_source` directly from DB `instruments.meta['sources']` (DB-backed subscriptions)."""
    by_source: dict[str, list[FetchTarget]] = {}
    for inst in instruments:
        raw_sources = inst.meta.get("sources") if isinstance(inst.meta, dict) else None
        if not isinstance(raw_sources, dict):
            continue
        for src_name, src_spec in raw_sources.items():
            if isinstance(src_spec, str):
                sym, cfg = src_spec, {}
            elif isinstance(src_spec, dict) and "symbol" in src_spec:
                sym = str(src_spec["symbol"])
                cfg = {k: v for k, v in src_spec.items() if k != "symbol"}
            else:
                continue
            cfg.setdefault("price_unit", inst.price_unit)
            by_source.setdefault(str(src_name), []).append(
                FetchTarget(
                    instrument_id=inst.instrument_id,
                    symbol=sym,
                    mic=inst.mic,
                    currency=inst.currency,
                    config=cfg,
                )
            )
    return {k: tuple(v) for k, v in by_source.items()}


def _search_builtin(query: str) -> list[Candidate]:
    tokens = [t for t in re.split(r"[\s:/_-]+", query.strip().lower()) if t]
    if not tokens:
        return []
    hits: list[Candidate] = []
    for cand in BUILTIN_CATALOG:
        haystack = " ".join([cand.instrument_id, cand.name, cand.ticker, cand.currency, *cand.aliases]).lower()
        if all(tok in haystack for tok in tokens):
            hits.append(cand)
    return hits


def _post_json(url: str, payload: Any, *, timeout: float = 12.0) -> Any:
    raw = http_post_json_bytes(url, payload, timeout=timeout)
    return json.loads(raw.decode("utf-8"))


def _enrich_lse_tidm(tidm: str, *, get_bytes=http_get_bytes) -> Candidate | None:
    clean = tidm.strip().upper()
    if not clean or not clean.isalnum():
        return None
    try:
        raw = get_bytes(
            f"https://apidata.londonstockexchange.com/nrdp/v1?tidm={clean}",
            headers={"Accept": "application/json", "User-Agent": "Mozilla/5.0"},
            timeout=10.0,
        )
        data = json.loads(raw.decode("utf-8")).get("data") or {}
    except Exception:
        return None
    isin = str(data.get("isinCode") or "").strip().upper()
    sedol = str(data.get("sedol") or "").strip()
    segment = str(data.get("segmentCode") or "").strip()
    quote_unit = str(data.get("currency") or "").strip().upper()
    if not (isin and sedol and segment and quote_unit):
        return None
    ccy = "GBP" if quote_unit == "GBX" else quote_unit
    name = str(data.get("issuerNameInstrumentName") or data.get("description") or clean).strip()
    typ = str(data.get("typology") or "").lower()
    kind = "etf" if "etf" in typ or "etp" in typ else "equity"
    return Candidate(
        instrument_id=f"XLON:{clean}:{ccy}",
        name=name,
        kind=kind,
        currency=ccy,
        mic="XLON",
        isin=isin,
        ticker=clean,
        fetchable_by=("lse",),
        sources={
            "lse": {
                "symbol": clean,
                "isin": isin,
                "sedol": sedol,
                "segment": segment,
                "quote_unit": quote_unit,
            }
        },
    )


def _search_euronext(query: str, *, get_bytes=http_get_bytes) -> list[Candidate]:
    url = f"https://live.euronext.com/en/instrumentSearch/searchJSON?q={urllib.parse.quote(query)}"
    try:
        raw = get_bytes(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"}, timeout=10.0)
        rows = json.loads(raw.decode("utf-8"))
    except Exception:
        return []
    if not isinstance(rows, list):
        return []
    out: list[Candidate] = []
    seen: set[tuple[str, str]] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        isin = str(row.get("isin") or "").strip().upper()
        mic = str(row.get("mic") or "").strip().upper()
        if not isin or not mic or (isin, mic) in seen:
            continue
        seen.add((isin, mic))
        label_html = str(row.get("label") or "")
        name = re.sub(r"<[^>]+>", " ", label_html)
        name = re.sub(r"\s+", " ", name).strip() or isin
        href = label_html.lower()
        kind = "bond" if "/bonds/" in href else ("etf" if "/etfs/" in href else "equity")
        price_unit = "pct_of_par" if kind == "bond" else "currency"
        ccy = "NOK" if mic == "XOSL" else "EUR"
        fetchable = ("euronext",) if mic in EURONEXT_MICS else ()
        sources = {"euronext": {"symbol": f"{isin}-{mic}", "isin": isin}} if fetchable else {}
        out.append(
            Candidate(
                instrument_id=f"{mic}:{isin}:{ccy}",
                name=name,
                kind=kind,
                currency=ccy,
                mic=mic,
                isin=isin,
                ticker=isin,
                price_unit=price_unit,
                fetchable_by=fetchable,
                sources=sources,
            )
        )
    return out


def _search_nasdaq(query: str, *, get_bytes=http_get_bytes) -> list[Candidate]:
    url = f"https://api.nasdaq.com/api/autocomplete/slookup/10?search={urllib.parse.quote(query)}"
    try:
        raw = get_bytes(
            url,
            headers={
                "User-Agent": "Mozilla/5.0",
                "Accept": "application/json",
                "Origin": "https://www.nasdaq.com",
                "Referer": "https://www.nasdaq.com/",
            },
            timeout=10.0,
        )
        rows = json.loads(raw.decode("utf-8")).get("data") or []
    except Exception:
        rows = []
    out: list[Candidate] = []
    for row in rows[:8]:
        if not isinstance(row, dict):
            continue
        sym = str(row.get("symbol") or "").strip().upper()
        name = str(row.get("name") or sym).strip()
        exch = str(row.get("exchange") or "").upper()
        if not sym or not exch:
            continue
        mic = "XNYS" if "NYSE" in exch else "XNAS"
        sub = str(row.get("subCategory") or name).lower()
        kind = "etf" if "etf" in sub or "trust" in sub or ("shares" in sub and "gold" in sub) else "equity"
        out.append(
            Candidate(
                instrument_id=f"{mic}:{sym}:USD",
                name=name,
                kind=kind,
                currency="USD",
                mic=mic,
                ticker=sym,
                fetchable_by=("nasdaq",),
                sources={"nasdaq": sym},
            )
        )
    if not out and re.fullmatch(r"[A-Za-z][A-Za-z0-9.-]{0,5}", query.strip()):
        sym = query.strip().upper()
        for assetclass, kind in (("stocks", "equity"), ("etf", "etf")):
            info_url = f"https://api.nasdaq.com/api/quote/{urllib.parse.quote(sym)}/info?assetclass={assetclass}"
            try:
                raw_info = get_bytes(info_url, timeout=10.0)
                info = (json.loads(raw_info.decode("utf-8")) or {}).get("data") or {}
            except Exception:
                info = {}
            if isinstance(info, dict) and str(info.get("symbol") or "").upper() == sym:
                exch = str(info.get("exchange") or "").upper()
                mic = "XNYS" if "NYSE" in exch else "XNAS"
                name = str(info.get("companyName") or sym).strip()
                out.append(
                    Candidate(
                        instrument_id=f"{mic}:{sym}:USD",
                        name=name,
                        kind=kind,
                        currency="USD",
                        mic=mic,
                        ticker=sym,
                        fetchable_by=("nasdaq",),
                        sources={"nasdaq": sym},
                    )
                )
                break
    return out


def _resolve_openfigi_isin(isin: str, *, post_json=_post_json, get_bytes=http_get_bytes) -> list[Candidate]:
    try:
        resp = post_json("https://api.openfigi.com/v3/mapping", [{"idType": "ID_ISIN", "idValue": isin}])
    except Exception:
        return []
    rows = resp[0].get("data") if isinstance(resp, list) and resp and isinstance(resp[0], dict) else None
    if not isinstance(rows, list):
        return []
    out: list[Candidate] = []
    seen_tidms: set[str] = set()
    seen_pairs: set[tuple[str, str]] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        exch = str(row.get("exchCode") or "").strip().upper()
        ticker = str(row.get("ticker") or "").strip().upper()
        name = str(row.get("name") or ticker or isin).strip()
        sec_type = str(row.get("securityType") or "").lower()
        if not exch or not ticker or exch not in BLOOMBERG_EXCH_TO_MIC:
            continue
        mic, src_name = BLOOMBERG_EXCH_TO_MIC[exch]
        if mic == "XLON":
            if ticker in seen_tidms:
                continue
            seen_tidms.add(ticker)
            enriched = _enrich_lse_tidm(ticker, get_bytes=get_bytes)
            if enriched is not None:
                out.append(enriched)
            continue
        if (mic, ticker) in seen_pairs:
            continue
        seen_pairs.add((mic, ticker))
        kind = "etf" if "etp" in sec_type or "etf" in sec_type else "equity"
        price_unit = "currency"
        if src_name == "euronext":
            ccy = "NOK" if mic == "XOSL" else "EUR"
            sources: dict[str, Any] = {"euronext": {"symbol": f"{isin}-{mic}", "isin": isin}}
        elif src_name == "boerse_frankfurt":
            ccy = "EUR"
            if any(tok in sec_type for tok in ("bond", "note", "debt", "fixed income", "corp")):
                kind = "bond"
                price_unit = "pct_of_par"
            sources = {
                "boerse_frankfurt": {
                    "symbol": isin,
                    "isin": isin,
                    "mic": mic,
                    "price_unit": price_unit,
                }
            }
        elif src_name == "nasdaq":
            ccy = "USD"
            sources = {"nasdaq": ticker}
        elif src_name == "hkex":
            ccy = "HKD"
            sources = {"hkex": ticker.zfill(5)} if ticker.isdigit() else {}
        elif src_name == "tmx":
            ccy = "CAD"
            sources = {"tmx": ticker}
        elif src_name == "sgx":
            ccy = "SGD"
            sources = {"sgx": ticker}
        elif src_name == "asx":
            ccy = "AUD"
            sources = {"asx": {"symbol": ticker, "isin": isin}}
        elif src_name in {"nse_cm", "bse_cm"}:
            ccy = "INR"
            sources = {src_name: {"symbol": ticker, "isin": isin}}
        elif src_name == "b3":
            ccy = "BRL"
            sources = {"b3": {"symbol": ticker, "isin": isin}}
        elif src_name == "twse":
            ccy = "TWD"
            sources = {"twse": ticker}
        elif src_name == "athex":
            ccy = "EUR"
            sources = {"athex": ticker}
        elif src_name == "aix":
            ccy = "USD"
            sources = {"aix": ticker}
        else:
            ccy = ""
            sources = {}
        fetchable = tuple(sources.keys())
        out.append(
            Candidate(
                instrument_id=f"{mic}:{ticker}:{ccy}" if ccy else f"{mic}:{ticker}",
                name=name,
                kind=kind,
                currency=ccy,
                mic=mic,
                isin=isin,
                ticker=ticker,
                price_unit=price_unit,
                fetchable_by=fetchable,
                sources=sources,
            )
        )
    return out


def resolve(
    query: str,
    *,
    currency: str | None = None,
    limit: int = 10,
    get_bytes=http_get_bytes,
    post_json=_post_json,
) -> list[Candidate]:
    """Resolve a human query (name, ticker, ISIN, or macro/commodity alias) via official venues only."""
    q = query.strip()
    if not q:
        return []
    ccy_filter = currency.strip().upper() if currency else None
    candidates: list[Candidate] = []

    # 1. Built-in macro/rates/FX/commodity catalog (instant, offline)
    candidates.extend(_search_builtin(q))

    # 2. Remote official-venue discovery
    upper = q.upper()
    if _ISIN_RE.fullmatch(upper):
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_enx = pool.submit(_search_euronext, upper, get_bytes=get_bytes)
            f_figi = pool.submit(_resolve_openfigi_isin, upper, post_json=post_json, get_bytes=get_bytes)
            candidates.extend(f_enx.result())
            candidates.extend(f_figi.result())
    else:
        with ThreadPoolExecutor(max_workers=3) as pool:
            f_enx = pool.submit(_search_euronext, q, get_bytes=get_bytes)
            f_ndq = pool.submit(_search_nasdaq, q, get_bytes=get_bytes)
            f_lse = pool.submit(_enrich_lse_tidm, q, get_bytes=get_bytes) if (q.isalnum() and len(q) <= 6) else None
            candidates.extend(f_ndq.result())
            candidates.extend(f_enx.result())
            if f_lse is not None:
                lse_hit = f_lse.result()
                if lse_hit is not None:
                    candidates.append(lse_hit)

    # Deduplicate by (isin or ticker, mic, currency), preferring fetchable official sources first
    dedup: dict[tuple[str, str | None, str], Candidate] = {}
    for c in candidates:
        if ccy_filter and c.currency.upper() != ccy_filter:
            continue
        key = (c.isin or c.ticker or c.instrument_id, c.mic, c.currency)
        prev = dedup.get(key)
        if prev is None or (len(c.fetchable_by) > len(prev.fetchable_by)):
            dedup[key] = c

    q_low = q.lower()

    def _rank_key(c: Candidate) -> tuple[int, int, int, str]:
        fetch_rank = 0 if c.fetchable_by else 1
        ticker_match = 0 if (c.ticker.lower() == q_low or (c.isin and c.isin.lower() == q_low)) else 1
        name_match = 0 if c.name.lower().startswith(q_low) else 1
        # Prefer built-in / primary equities/ETFs over Euronext structured notes/warrants
        primary_rank = 0 if c.kind in {"rate", "fx", "commodity", "index", "equity", "etf"} else 1
        return (fetch_rank, ticker_match, name_match, primary_rank, c.instrument_id)

    ranked = sorted(dedup.values(), key=_rank_key)
    return ranked[:limit]
