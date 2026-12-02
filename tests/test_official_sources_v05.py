"""Synthetic offline contract tests for v0.5.0 Tier A + Tier B official swap, sovereign, and exchange sources."""

from __future__ import annotations

import io
import unittest
import zipfile
from datetime import UTC, date, datetime

from eod_market_data.calendars import WeekdaySessionCalendar
from eod_market_data.models import ProviderSchemaError
from eod_market_data.sources import (
    AsxSource,
    BoeYieldCurveSource,
    CmeTermSofrSource,
    DtccSdrSwapsSource,
    HkmaSource,
    ImfFxSource,
    MofJgbSource,
    RiksbankSwestrSource,
    SgxSource,
    TmxSource,
    TreasurySource,
    parse_asx_key_statistics,
    parse_boe_curve_xlsx,
    parse_cboe_index_csv,
    parse_cme_term_sofr,
    parse_dtcc_sdr_rates_csv,
    parse_hkma_fx,
    parse_hkma_hibor,
    parse_imf_sdr_tsv,
    parse_mof_jgb_csv,
    parse_riksbank_swestr,
    parse_sgx_stock,
    parse_tmx_timeseries,
    parse_treasury_csv,
)


def _synthetic_boe_xlsx() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<sheets><sheet name="4. spot curve" sheetId="1"/></sheets></workbook>',
        )
        zf.writestr(
            "xl/sharedStrings.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            "<si><t>years:</t></si></sst>",
        )
        # Excel serial 46357 = 2026-12-01 (1899-12-30 + 46357 days)
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
            '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1"><v>2</v></c><c r="C1"><v>10</v></c></row>'
            '<row r="2"><c r="A2"><v>46357</v></c><c r="B2"><v>4.15</v></c><c r="C2"><v>4.55</v></c></row>'
            "</sheetData></worksheet>",
        )
    return buf.getvalue()


class OfficialSourcesV05Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.cal = WeekdaySessionCalendar()
        self.now = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)

    def test_swaps_dtcc_cme_and_boe_ois(self):
        sdr_csv = (
            "Action type,Event type,Package indicator,Notional currency-Leg 1,Notional currency-Leg 2,"
            "Effective Date,Expiration Date,Fixed rate-Leg 1,Fixed rate-Leg 2\n"
            "NEWT,TRAD,false,USD,USD,2026-12-03,2031-12-03,0.0450,\n"
            "NEWT,TRAD,false,USD,USD,2026-12-03,2031-12-03,0.0460,\n"
            "NEWT,TRAD,false,USD,USD,2026-12-03,2031-12-03,,0.0458\n"
            "NEWT,TRAD,true,USD,USD,2026-12-03,2031-12-03,0.0999,\n"  # ignored package
        )
        dtcc = parse_dtcc_sdr_rates_csv(sdr_csv, date(2026, 12, 1), currencies={"USD"})
        self.assertEqual(len(dtcc.points), 1)
        self.assertEqual(dtcc.points[0].series_id, "SWAP_USD:5Y")
        self.assertAlmostEqual(dtcc.points[0].value, 0.0458)

        cme = parse_cme_term_sofr(
            {
                "resultsStrip": [
                    {
                        "date": "2026-12-01",
                        "rates": {
                            "sofrRatesFixing": [{"term": "3M", "price": "4.25"}, {"term": "1Y", "price": "4.60"}]
                        },
                        "average30day": 3.93,
                    }
                ]
            },
            start=date(2026, 12, 1),
            end=date(2026, 12, 1),
        )
        by_sid = {p.series_id: p.value for p in cme.points}
        self.assertAlmostEqual(by_sid["CME_SOFR:3M"], 0.0425)
        self.assertAlmostEqual(by_sid["CME_SOFR:1Y"], 0.0460)
        self.assertAlmostEqual(by_sid["CME_SOFR:AVG30D"], 0.0393)

        boe = parse_boe_curve_xlsx(
            _synthetic_boe_xlsx(),
            sheet_name="4. spot curve",
            curve_id="BOE_OIS",
            start=date(2026, 12, 1),
            end=date(2026, 12, 1),
        )
        boe_by = {p.series_id: p.value for p in boe.points}
        self.assertAlmostEqual(boe_by["BOE_OIS:2Y"], 0.0415)
        self.assertAlmostEqual(boe_by["BOE_OIS:10Y"], 0.0455)

    def test_sovereign_rates_jgb_hkma_swestr_imf_and_treasury_modes(self):
        jgb = parse_mof_jgb_csv("Interest Rate (December 2026)\nDate,2Y,10Y\n2026/12/1,1.81,2.724\n")
        self.assertAlmostEqual({p.series_id: p.value for p in jgb.points}["JGB:10Y"], 0.02724)

        hibor = parse_hkma_hibor({"result": {"records": [{"end_of_day": "2026-11-30", "ir_3m": 3.21}]}})
        self.assertAlmostEqual(hibor.points[0].value, 0.0321)

        hkfx = parse_hkma_fx({"result": {"records": [{"end_of_day": "2026-11-30", "usd": 7.845, "eur": 8.75}]}})
        self.assertAlmostEqual({p.series_id: p.value for p in hkfx.points}["USD/HKD"], 7.845)

        sw = parse_riksbank_swestr([{"date": "2026-11-30", "rate": 1.897}])
        self.assertAlmostEqual(sw.points[0].value, 0.01897)

        imf_tsv = "Header\nCurrency\tDecember 01, 2026\nU.S. dollar\t0.745645\nEuro\t0.813275\n\nSecond section\n"
        imf = parse_imf_sdr_tsv(imf_tsv, currencies={"USD", "EUR"})
        self.assertAlmostEqual({p.series_id: p.value for p in imf.points}["USD/XDR"], 0.745645)

        real_csv = 'Date,"5 YR","10 YR"\n12/01/2026,2.69,2.88\n'
        real = parse_treasury_csv(real_csv, curve_id="UST_REAL")
        self.assertAlmostEqual({p.series_id: p.value for p in real.points}["UST_REAL:10Y"], 0.0288)

        bills_csv = 'Date,"13 WEEKS COUPON EQUIVALENT"\n12/01/2026,4.35\n'
        bills = parse_treasury_csv(bills_csv, curve_id="UST_BILL")
        self.assertAlmostEqual(bills.points[0].value, 0.0435)

    def test_exchanges_tmx_sgx_asx_and_cboe_commodity_vol(self):
        tmx = parse_tmx_timeseries(
            {
                "data": {
                    "getTimeSeriesData": [
                        {
                            "dateTime": "2026-12-01T09:30:00-05:00",
                            "open": 269.0,
                            "high": 270.5,
                            "low": 265.0,
                            "close": 266.0,
                            "volume": 100,
                        },
                        {
                            "dateTime": "2026-12-01T13:30:00-05:00",
                            "open": 266.0,
                            "high": 267.0,
                            "low": 264.0,
                            "close": 264.72,
                            "volume": 200,
                        },
                    ]
                }
            },
            "XTSE:DEMO",
            start=date(2026, 12, 1),
            end=date(2026, 12, 1),
            calendar=self.cal,
            now=self.now,
        )
        self.assertAlmostEqual(tmx.bars[0].open or 0.0, 269.0)
        self.assertAlmostEqual(tmx.bars[0].close, 264.72)
        self.assertAlmostEqual(tmx.bars[0].volume or 0.0, 300.0)

        sgx = parse_sgx_stock(
            {"data": {"prices": [{"nc": "D05", "ptd": "20261201", "pv": 66.6}]}},
            "XSES:D05",
            code="D05",
            session=date(2026, 12, 1),
        )
        self.assertAlmostEqual(sgx.bars[0].close, 66.6)
        with self.assertRaises(ProviderSchemaError):
            parse_sgx_stock(
                {"data": {"prices": [{"nc": "D05", "ptd": "20261130", "pv": 66.6}]}},
                "XSES:D05",
                code="D05",
                session=date(2026, 12, 1),
            )

        asx = parse_asx_key_statistics(
            {"data": {"isin": "AU000000DEMO", "priceClose": 55.65}},
            "XASX:DEMO",
            session=date(2026, 12, 1),
            expected_isin="AU000000DEMO",
        )
        self.assertAlmostEqual(asx.bars[0].close, 55.65)

        ovx = parse_cboe_index_csv("DATE,OVX\n12/01/2026,38.40\n", "IDX:OVX")
        self.assertAlmostEqual(ovx.bars[0].close, 38.40)

        for src in (
            DtccSdrSwapsSource(),
            CmeTermSofrSource(),
            BoeYieldCurveSource(mode="ois"),
            TreasurySource(mode="real"),
            TreasurySource(mode="bills"),
            MofJgbSource(),
            HkmaSource(mode="hibor"),
            RiksbankSwestrSource(),
            ImfFxSource(),
            TmxSource(),
            SgxSource(),
            AsxSource(),
        ):
            self.assertTrue(src.name)
            self.assertEqual(src.basis, "unadjusted")
