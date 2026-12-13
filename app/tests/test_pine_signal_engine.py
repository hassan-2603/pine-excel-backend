from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from app.services.excel_engine import (
    ExcelCalculationEngine,
    ExcelSeriesType,
    ReferencePriceType,
)
from app.services.instrument_specs import build_zebu_option_symbol, calculate_option_strike
from app.services.pine_signal_engine import PineSignalEngine, PineStrategyParams

IST = ZoneInfo("Asia/Kolkata")


def test_pine_strike_and_symbol_construction():
    # NIFTY spread=50, close=24833 -> modulo=33 >= 25 -> ATM=24850
    assert calculate_option_strike(Decimal("24833"), 50, 0, "BUY") == 24850
    assert calculate_option_strike(Decimal("24833"), 50, 1, "BUY") == 24900
    assert calculate_option_strike(Decimal("24833"), 50, 1, "SELL") == 24800

    # BANKNIFTY spread=100, close=52140 -> modulo=40 < 50 -> ATM=52100
    assert calculate_option_strike(Decimal("52140"), 100, 0, "BUY") == 52100

    assert build_zebu_option_symbol("NIFTY", "19", "MAY", "26", "C", 24850) == "NIFTY19MAY26C24850"
    assert build_zebu_option_symbol("BANKNIFTY", "19", "MAY", "26", "P", 52100) == "BANKNIFTY19MAY26P52100"
    assert (
        build_zebu_option_symbol("SENSEX", "19", "MAY", "26", "C", 80000, "SENSEX_WEEKLY_INDEX")
        == "SENSEX2651980000CE"
    )


def test_pine_buy_entry_signal_and_session_filters():
    excel = ExcelCalculationEngine()
    ls = excel.generate(
        instrument="NIFTY",
        reference_price=Decimal("24833"),
        series_type=ExcelSeriesType.INDEX_SMALL,
        reference_price_type=ReferencePriceType.INDEX_PREV_CLOSE,
        trading_date=date(2026, 12, 14),
    )

    params = PineStrategyParams(
        instrument="NIFTY",
        trade_direction="BUY",
        lots=2,
        strike_step=0,
        expiry_day="19",
        expiry_month="MAY",
        expiry_year_2d="26",
    )
    pine = PineSignalEngine(params)
    pine.set_previous_day_close(Decimal("24833"), date(2026, 12, 14))

    # Price inside PL_SIDE[0]: between PL-1 (24890.1159) and PL-2 (24927.3654)
    # Before market open (09:00) -> no entry armed
    sig_pre = pine.on_bar_or_tick(
        Decimal("24900"), ls, datetime(2026, 12, 14, 9, 0, tzinfo=IST), has_open_position=False
    )
    assert sig_pre is None
    assert pine.pending_buy_armed is False

    # During entry session (09:30) -> latches BP1 = 24927.3654 and arms BUY stop
    sig_arm = pine.on_bar_or_tick(
        Decimal("24900"), ls, datetime(2026, 12, 14, 9, 30, tzinfo=IST), has_open_position=False
    )
    assert sig_arm is None
    assert pine.bp1 == Decimal("24927.3654")
    assert pine.pending_buy_armed is True

    # Breakout above BP1 -> triggers BUY CE signal with qty = 2 * 65 = 130
    sig_go = pine.on_bar_or_tick(
        Decimal("24928"), ls, datetime(2026, 12, 14, 9, 31, tzinfo=IST), has_open_position=False
    )
    assert sig_go is not None
    assert sig_go.direction == "BUY"
    assert sig_go.option_type == "CE"
    assert sig_go.order_transaction_type == "B"
    assert sig_go.order_quantity == 130
    assert sig_go.option_symbol == "NIFTY19MAY26C24950"
