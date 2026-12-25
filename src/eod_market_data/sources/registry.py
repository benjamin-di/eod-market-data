"""Built-in source registry: construction plus each source's publication calendar and expected lag (stdlib only)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..models import MarketDataError
from . import (
    AixSource,
    AlphaVantageSource,
    AsxSource,
    AthexSource,
    B3CotahistSource,
    BankOfCanadaSource,
    BisFxSource,
    BoerseFrankfurtSource,
    BoeYieldCurveSource,
    CboeIndexSource,
    CentralBankSeriesSource,
    CmeTermSofrSource,
    DtccSdrSwapsSource,
    EcbExrSource,
    EiaSpotSource,
    EuronextSource,
    HkexFuturesSource,
    HkexSource,
    HkmaSource,
    ImfFxSource,
    IndiaUdiffSource,
    LseSource,
    MofJgbSource,
    NasdaqSource,
    NyFedRatesSource,
    RiksbankSwestrSource,
    SgxSource,
    ShfeIneFuturesSource,
    TaifexSource,
    TmxSource,
    TreasurySource,
    TwelveDataEquitySource,
    TwelveDataFxSource,
    TwelveDataSpotSource,
    TwseSource,
    WorldBankCommoditySource,
    ZceFuturesSource,
)


@dataclass(frozen=True)
class SourceInfo:
    """How a source publishes.

    `calendar_mic` is the session calendar used for targets without a venue of their own.
    `max_sessions_behind` is how many completed sessions the newest observation may trail before
    the source counts as overdue: normal publication lag plus room for one local holiday.
    `has_history` is False when the provider only serves recent days, so a backfill is pointless.
    """

    calendar_mic: str = "XNYS"
    max_sessions_behind: int = 3
    has_history: bool = True


# Euronext Paris closes on exactly the TARGET holidays, so XPAR stands in for the ECB calendar.
SOURCE_INFO: dict[str, SourceInfo] = {
    "treasury": SourceInfo("XNYS", 3),
    "treasury_real": SourceInfo("XNYS", 3),
    "treasury_bills": SourceInfo("XNYS", 3),
    "nyfed": SourceInfo("XNYS", 3),
    "cme_sofr": SourceInfo("XNYS", 4, has_history=False),
    "dtcc_sdr": SourceInfo("XNYS", 4, has_history=False),
    "cboe": SourceInfo("XNYS", 3),
    "eia_spot": SourceInfo("XNYS", 10),  # weekly release
    "ecb": SourceInfo("XPAR", 3),
    "bis": SourceInfo("XPAR", 10),  # weekly release
    "centralbank": SourceInfo("XPAR", 10),
    "boc": SourceInfo("XTSE", 3),
    "boc_yields": SourceInfo("XTSE", 4),
    "boc_bcpi": SourceInfo("XTSE", 10),  # weekly release
    "boe_ois": SourceInfo("XLON", 5),
    "boe_gilts": SourceInfo("XLON", 5),
    "boe_gilts_real": SourceInfo("XLON", 5),
    "mof_jgb": SourceInfo("XTKS", 4),
    "swestr": SourceInfo("XSTO", 4),
    "hkma_fx": SourceInfo("XHKG", 45, has_history=False),  # monthly bulletin (fixed recent window)
    "hkma_hibor": SourceInfo("XHKG", 45, has_history=False),  # monthly bulletin (fixed recent window)
    "imf_fx": SourceInfo("XNYS", 5, has_history=False),
    "worldbank_cmo": SourceInfo("XNYS", 50),  # monthly release
}
_PROVIDER_INFO_ALIASES: dict[str, str] = {
    "boe_curves": "boe_ois",
    "hkma": "hkma_hibor",
}
_DEFAULT_INFO = SourceInfo(has_history=False)


def source_info(name: str) -> SourceInfo:
    """Return publication metadata; exchange sources use each target's own venue calendar."""
    canonical = _PROVIDER_INFO_ALIASES.get(name, name)
    return SOURCE_INFO.get(canonical, _DEFAULT_INFO)


def builtin_source(name: str, calendar: Any) -> Any:
    if name == "lse":
        return LseSource(calendar=calendar)
    if name == "euronext":
        return EuronextSource(calendar=calendar)
    if name == "boerse_frankfurt":
        return BoerseFrankfurtSource(calendar=calendar)
    if name == "hkex":
        return HkexSource(calendar=calendar)
    if name == "hkex_futures":
        return HkexFuturesSource()
    if name == "nasdaq":
        return NasdaqSource(calendar=calendar)
    if name == "treasury":
        return TreasurySource(mode="par")
    if name == "treasury_real":
        return TreasurySource(mode="real")
    if name == "treasury_bills":
        return TreasurySource(mode="bills")
    if name == "nyfed":
        return NyFedRatesSource()
    if name == "dtcc_sdr":
        return DtccSdrSwapsSource()
    if name == "cme_sofr":
        return CmeTermSofrSource()
    if name == "boe_ois":
        return BoeYieldCurveSource(mode="ois")
    if name == "boe_gilts":
        return BoeYieldCurveSource(mode="nominal")
    if name == "boe_gilts_real":
        return BoeYieldCurveSource(mode="real")
    if name == "mof_jgb":
        return MofJgbSource()
    if name == "hkma_hibor":
        return HkmaSource(mode="hibor")
    if name == "hkma_fx":
        return HkmaSource(mode="fx")
    if name == "swestr":
        return RiksbankSwestrSource()
    if name == "imf_fx":
        return ImfFxSource()
    if name == "boc":
        return BankOfCanadaSource(mode="fx")
    if name == "boc_yields":
        return BankOfCanadaSource(mode="yields")
    if name == "boc_bcpi":
        return BankOfCanadaSource(mode="bcpi")
    if name == "eia_spot":
        return EiaSpotSource()
    if name in {"shfe", "ine"}:
        return ShfeIneFuturesSource(venue=name)
    if name == "zce":
        return ZceFuturesSource()
    if name == "worldbank_cmo":
        return WorldBankCommoditySource()
    if name == "cboe":
        return CboeIndexSource()
    if name in {"nse_cm", "bse_cm", "nse_fo"}:
        return IndiaUdiffSource(venue=name)
    if name == "b3":
        return B3CotahistSource()
    if name == "twse":
        return TwseSource()
    if name == "taifex":
        return TaifexSource()
    if name == "tmx":
        return TmxSource(calendar=calendar)
    if name == "sgx":
        return SgxSource()
    if name == "asx":
        return AsxSource()
    if name == "athex":
        return AthexSource()
    if name == "aix":
        return AixSource()
    if name == "alphavantage":
        return AlphaVantageSource()
    if name == "twelvedata":
        return TwelveDataFxSource()
    if name == "twelvedata_equity":
        return TwelveDataEquitySource()
    if name == "twelvedata_spot":
        return TwelveDataSpotSource()
    if name == "ecb":
        return EcbExrSource()
    if name == "bis":
        return BisFxSource()
    if name == "centralbank":
        return CentralBankSeriesSource()
    if name == "yfinance":
        from .yfinance import YFinanceSource

        return YFinanceSource(calendar=calendar)
    raise MarketDataError(f"Unknown built-in source: {name!r}", code="unknown_source")
