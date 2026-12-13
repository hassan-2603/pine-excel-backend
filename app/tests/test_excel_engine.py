from datetime import date
from decimal import Decimal
import pytest

from app.services.excel_engine import (
    ExcelCalculationEngine,
    ExcelSeriesType,
    ReferencePriceType,
)


def test_sheet1_bnf_expiry_standard_exact_workbook_parity():
    """Verifies Sheet1 Rows 1-3 (BNF - Expiry, ref=24334) formula-by-formula against workbook cells."""
    engine = ExcelCalculationEngine()
    ls = engine.generate(
        instrument="BANKNIFTY",
        reference_price=Decimal("24334"),
        series_type=ExcelSeriesType.BNF_EXPIRY_STANDARD,
        reference_price_type=ReferencePriceType.INDEX_PREV_CLOSE,
        trading_date=date(2026, 12, 14),
    )

    assert len(ls.negative_levels) == 58
    assert len(ls.positive_levels) == 58

    # Spot-check exact workbook values from Sheet1 Row 2 (Negative) & Row 3 (Positive)
    neg_by_pct = {pt.percentage: pt.price for pt in ls.negative_levels}
    pos_by_pct = {pt.percentage: pt.price for pt in ls.positive_levels}

    assert neg_by_pct[Decimal("0.023")] == Decimal("23774.318")
    assert neg_by_pct[Decimal("0.038")] == Decimal("23409.308")
    assert neg_by_pct[Decimal("0.05")] == Decimal("23117.3")
    assert neg_by_pct[Decimal("0.0786")] == Decimal("22421.3476")
    assert neg_by_pct[Decimal("0.5")] == Decimal("12167")
    assert neg_by_pct[Decimal("0.961")] == Decimal("949.026")
    assert neg_by_pct[Decimal("0.986")] == Decimal("340.676")
    assert neg_by_pct[Decimal("1")] == Decimal("0")

    assert pos_by_pct[Decimal("0.023")] == Decimal("24893.682")
    assert pos_by_pct[Decimal("0.038")] == Decimal("25258.692")
    assert pos_by_pct[Decimal("0.0786")] == Decimal("26246.6524")
    assert pos_by_pct[Decimal("0.5")] == Decimal("36501")
    assert pos_by_pct[Decimal("0.986")] == Decimal("48327.324")
    assert pos_by_pct[Decimal("1")] == Decimal("48668")

    # Verify 0.161 and 0.261 are NOT present in BNF - Expiry (workbook exactness)
    assert Decimal("0.161") not in neg_by_pct
    assert Decimal("0.261") not in neg_by_pct


def test_sheet1_and_sheet2_index_small_exact_workbook_parity():
    """Verifies Sheet1 Rows 6-8 & Sheet2 Rows 19-21 (bnf Expiry -small, ref=24833)."""
    engine = ExcelCalculationEngine()
    ls = engine.generate(
        instrument="BANKNIFTY",
        reference_price=Decimal("24833"),
        series_type=ExcelSeriesType.INDEX_SMALL,
        reference_price_type=ReferencePriceType.INDEX_PREV_CLOSE,
        trading_date=date(2026, 12, 14),
    )

    assert len(ls.negative_levels) == 30
    assert len(ls.positive_levels) == 30

    neg = {pt.percentage: pt.price for pt in ls.negative_levels}
    pos = {pt.percentage: pt.price for pt in ls.positive_levels}

    assert neg[Decimal("0.0023")] == Decimal("24775.8841")
    assert neg[Decimal("0.00786")] == Decimal("24637.81262")
    assert neg[Decimal("0.0161")] == Decimal("24433.1887")  # Present in Sheet1/Sheet2!
    assert neg[Decimal("0.0261")] == Decimal("24184.8587")  # Present in Sheet1/Sheet2!
    assert neg[Decimal("0.05")] == Decimal("23591.35")

    assert pos[Decimal("0.0023")] == Decimal("24890.1159")
    assert pos[Decimal("0.0161")] == Decimal("25232.8113")
    assert pos[Decimal("0.05")] == Decimal("26074.65")


def test_sheet1_sheet3_sheet4_option_premium_series_exact_parity():
    """Verifies Option Premium Extended (Sheet1/Sheet4) & Core (Sheet3/Sheet4) exact values."""
    engine = ExcelCalculationEngine()

    # Sheet1 Rows 11-13: independent negative ref (492) and positive ref (529)
    ls_s1 = engine.generate(
        instrument="NIFTY24100PE",
        reference_price=Decimal("529"),
        negative_reference_price=Decimal("492"),
        series_type=ExcelSeriesType.OPTION_PREMIUM_EXTENDED,
        reference_price_type=ReferencePriceType.OPTION_PREV_CLOSE,
        trading_date=date(2026, 12, 14),
    )
    assert len(ls_s1.negative_levels) == 11
    assert len(ls_s1.positive_levels) == 11
    assert ls_s1.negative_levels[0].price == Decimal("378.84")
    assert ls_s1.negative_levels[4].price == Decimal("105.288")
    assert ls_s1.negative_levels[5].price == Decimal("0")
    assert ls_s1.negative_levels[10].price == Decimal("-492")
    assert ls_s1.positive_levels[0].price == Decimal("650.67")
    assert ls_s1.positive_levels[5].price == Decimal("1058")
    assert ls_s1.positive_levels[10].price == Decimal("1587")
    # Unified tradeable ladder must exclude <= 0 prices
    assert all(pt.price > 0 for pt in ls_s1.unified_ladder)

    # Sheet3 Nifty 22700 CE (ref=803)
    ls_s3 = engine.generate(
        instrument="NIFTY22700CE",
        reference_price=Decimal("803"),
        series_type=ExcelSeriesType.OPTION_PREMIUM_CORE,
        reference_price_type=ReferencePriceType.OPTION_PREV_CLOSE,
        trading_date=date(2026, 12, 14),
    )
    assert [pt.price for pt in ls_s3.negative_levels] == [
        Decimal("618.31"), Decimal("497.86"), Decimal("401.5"),
        Decimal("313.17"), Decimal("171.842"), Decimal("0"),
    ]
    assert [pt.price for pt in ls_s3.positive_levels] == [
        Decimal("987.69"), Decimal("1108.14"), Decimal("1204.5"),
        Decimal("1292.83"), Decimal("1434.158"), Decimal("1606"),
    ]

    # Sheet4 Bank Nifty 58100 PE (ref=1069)
    ls_s4 = engine.generate(
        instrument="BANKNIFTY58100PE",
        reference_price=Decimal("1069"),
        series_type=ExcelSeriesType.OPTION_PREMIUM_CORE,
        reference_price_type=ReferencePriceType.OPTION_PREV_CLOSE,
        trading_date=date(2026, 12, 14),
    )
    assert ls_s4.negative_levels[0].price == Decimal("823.13")
    assert ls_s4.positive_levels[4].price == Decimal("1909.234")
    assert ls_s4.positive_levels[5].price == Decimal("2138")


def test_isolation_and_stale_date_rejection():
    engine = ExcelCalculationEngine()
    # Cannot apply option series to index reference type
    with pytest.raises(ValueError, match="Cannot apply option premium series"):
        engine.generate(
            instrument="NIFTY",
            reference_price=Decimal("24000"),
            series_type=ExcelSeriesType.OPTION_PREMIUM_CORE,
            reference_price_type=ReferencePriceType.INDEX_PREV_CLOSE,
            trading_date=date(2026, 12, 14),
        )

    # Stale trading day must be rejected
    engine.generate(
        instrument="NIFTY",
        reference_price=Decimal("24000"),
        series_type=ExcelSeriesType.INDEX_SMALL,
        reference_price_type=ReferencePriceType.INDEX_PREV_CLOSE,
        trading_date=date(2026, 12, 13),
    )
    with pytest.raises(ValueError, match="Stale levels detected"):
        engine.get_active_levels(
            instrument="NIFTY",
            reference_price_type=ReferencePriceType.INDEX_PREV_CLOSE,
            series_type=ExcelSeriesType.INDEX_SMALL,
            expected_trading_date=date(2026, 12, 14),
        )
