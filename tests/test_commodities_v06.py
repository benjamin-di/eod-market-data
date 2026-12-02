"""Synthetic offline contract tests for v0.6.0 official commodity sources (EIA, SHFE, INE, ZCE, World Bank, BoC BCPI)."""

from __future__ import annotations

import io
import unittest
import zipfile
from datetime import UTC, date, datetime

from eod_market_data.models import ProviderSchemaError
from eod_market_data.sources import (
    BankOfCanadaSource,
    EiaSpotSource,
    FetchTarget,
    ShfeIneFuturesSource,
    TwelveDataSpotSource,
    WorldBankCommoditySource,
    ZceFuturesSource,
    parse_boc_bcpi,
    parse_eia_spot_html,
    parse_shfe_ine_json,
    parse_twelvedata_spot_metal,
    parse_worldbank_cmo_xlsx,
    parse_zce_daily_txt,
)


def _synthetic_worldbank_xlsx() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<sheets><sheet name="Monthly Prices" sheetId="1"/></sheets></workbook>',
        )
        zf.writestr(
            "xl/sharedStrings.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            "<si><t>Crude oil, Brent</t></si><si><t>Gold</t></si><si><t>2026M10</t></si></sst>",
        )
        # Note sparse column letters: A=date, C=Brent, BR=Gold
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
            '<row r="5"><c r="C5" t="s"><v>0</v></c><c r="BR5" t="s"><v>1</v></c></row>'
            '<row r="7"><c r="A7" t="s"><v>2</v></c><c r="C7"><v>125.0</v></c><c r="BR7"><v>4105.0</v></c></row>'
            "</sheetData></worksheet>",
        )
    return buf.getvalue()


class CommoditiesV06Tests(unittest.TestCase):
    def test_eia_spot_html_parser(self):
        html = (
            "<table><tr>"
            "<td class='B6'>&nbsp;&nbsp;2026 Nov-23 to Nov-27</td>"
            "<td class='B3'>81.42</td><td class='B3'>82.24</td><td class='B3'></td>"
            "<td class='B3'></td><td class='B3'></td></tr></table>"
        )
        batch = parse_eia_spot_html(html, "CMD:WTI", start=date(2026, 11, 23), end=date(2026, 11, 27))
        self.assertEqual(len(batch.bars), 2)
        self.assertEqual(batch.bars[0].trade_date, date(2026, 11, 23))
        self.assertAlmostEqual(batch.bars[0].close, 81.42)
        self.assertEqual(batch.bars[1].trade_date, date(2026, 11, 24))
        self.assertAlmostEqual(batch.bars[1].close, 82.24)

    def test_shfe_ine_and_zce_bulk_futures(self):
        shfe_payload = {
            "report_date": "20261201",
            "o_curinstrument": [
                {
                    "PRODUCTID": "au_f",
                    "DELIVERYMONTH": "2702",
                    "OPENPRICE": 950.0,
                    "HIGHESTPRICE": 962.0,
                    "LOWESTPRICE": 948.0,
                    "CLOSEPRICE": 960.0,
                    "SETTLEMENTPRICE": 958.5,
                    "VOLUME": 12000,
                }
            ],
        }
        shfe = parse_shfe_ine_json(
            shfe_payload,
            (FetchTarget("XSGE:AU2702", "AU2702"),),
            date(2026, 12, 1),
            provider="shfe",
        )
        self.assertAlmostEqual(shfe.bars[0].close, 958.5)
        self.assertAlmostEqual(shfe.bars[0].volume or 0.0, 12000.0)

        with self.assertRaises(ProviderSchemaError):
            parse_shfe_ine_json(shfe_payload, (FetchTarget("XSGE:AU2702", "AU2702"),), date(2026, 12, 2))

        zce_txt = (
            "郑州商品交易所期货每日行情表(2026-12-01)\n"
            "合约代码|昨结算|今开盘|最高价|最低价|今收盘|今结算|涨跌1|涨跌2|成交量(手)|持仓量\n"
            "SR701 |5,800.00|5,810.00|5,850.00|5,790.00|5,840.00|5,830.00|40|30|45,000|100,000\n"
        )
        zce = parse_zce_daily_txt(zce_txt, (FetchTarget("XZCE:SR701", "SR701"),), date(2026, 12, 1))
        self.assertAlmostEqual(zce.bars[0].close, 5830.0)
        self.assertAlmostEqual(zce.bars[0].volume or 0.0, 45000.0)

    def test_worldbank_sparse_xlsx_and_boc_bcpi(self):
        wb = parse_worldbank_cmo_xlsx(
            _synthetic_worldbank_xlsx(),
            (FetchTarget("CMD:BRENT", "Crude oil, Brent"), FetchTarget("CMD:GOLD", "Gold")),
            start=date(2026, 10, 1),
            end=date(2026, 10, 31),
        )
        by_id = {b.instrument_id: b for b in wb.bars}
        self.assertEqual(by_id["CMD:BRENT"].trade_date, date(2026, 10, 31))
        self.assertAlmostEqual(by_id["CMD:BRENT"].close, 125.0)
        self.assertAlmostEqual(by_id["CMD:GOLD"].close, 4105.0)

        bcpi = parse_boc_bcpi(
            {"observations": [{"d": "2026-11-18", "W.BCPI": {"v": "691.39"}, "W.ENER": {"v": "1478.94"}}]},
            start=date(2026, 11, 1),
            end=date(2026, 11, 30),
        )
        by_sid = {b.instrument_id: b.close for b in bcpi.bars}
        self.assertAlmostEqual(by_sid["BCPI:TOTAL"], 691.39)
        self.assertAlmostEqual(by_sid["BCPI:ENERGY"], 1478.94)

        for src in (
            EiaSpotSource(),
            ShfeIneFuturesSource(venue="shfe"),
            ShfeIneFuturesSource(venue="ine"),
            ZceFuturesSource(),
            WorldBankCommoditySource(),
            BankOfCanadaSource(mode="bcpi"),
            TwelveDataSpotSource(),
        ):
            self.assertTrue(src.name)
            self.assertEqual(src.basis, "unadjusted")

    def test_twelvedata_spot_metal_1700_ny_and_guards(self):
        payload = {
            "status": "ok",
            "meta": {
                "symbol": "XAU/USD",
                "interval": "1h",
                "currency_base": "Gold Spot",
                "currency_quote": "US Dollar",
                "type": "Precious Metal",
            },
            "values": [
                {"datetime": "2026-12-01 15:00:00", "close": "4100.0"},
                {"datetime": "2026-12-01 16:00:00", "close": "4112.5"},
            ],
        }
        # Completed after 17:05 NY (22:05 UTC in EST)
        batch = parse_twelvedata_spot_metal(
            payload,
            instrument_id="CMD:XAUUSD.CLOSE",
            symbol="XAU/USD",
            start=date(2026, 12, 1),
            end=date(2026, 12, 1),
            now=datetime(2026, 12, 1, 22, 10, tzinfo=UTC),
        )
        self.assertEqual(len(batch.bars), 1)
        self.assertAlmostEqual(batch.bars[0].close, 4112.5)

        # Rejected before 17:05 NY completion
        with self.assertRaises(ProviderSchemaError):
            parse_twelvedata_spot_metal(
                payload,
                instrument_id="CMD:XAUUSD.CLOSE",
                symbol="XAU/USD",
                start=date(2026, 12, 1),
                end=date(2026, 12, 1),
                now=datetime(2026, 12, 1, 21, 50, tzinfo=UTC),
            )

        # Rejected on meta mismatch
        bad_meta = {**payload, "meta": {**payload["meta"], "currency_quote": "Euro"}}
        with self.assertRaises(ProviderSchemaError):
            parse_twelvedata_spot_metal(
                bad_meta,
                instrument_id="CMD:XAUUSD.CLOSE",
                symbol="XAU/USD",
                start=date(2026, 12, 1),
                end=date(2026, 12, 1),
                now=datetime(2026, 12, 1, 22, 10, tzinfo=UTC),
            )
