from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo
import pytest

from app.services.excel_engine import ExcelSeriesType, LevelPoint
from app.services.level_manager import (
    FinalTargetRule,
    SequentialLevelManager,
    TradeDirection,
    TradeLifecycleState,
)

IST = ZoneInfo("Asia/Kolkata")


def _make_sample_ladder() -> list[LevelPoint]:
    prices = ["100", "110", "120", "130", "140", "150", "160"]
    return [
        LevelPoint(
            series_type=ExcelSeriesType.OPTION_PREMIUM_CORE,
            polarity="POSITIVE",
            sequence_no=i + 1,
            percentage=Decimal(f"0.{i + 1}"),
            price=Decimal(p),
            label=f"L{i + 1}",
        )
        for i, p in enumerate(prices)
    ]


def test_buy_sequential_progression_through_final_target():
    ladder = _make_sample_ladder()  # L1=100, L2=110, L3=120, L4=130, L5=140, L6=150, L7=160
    t0 = datetime(2026, 12, 14, 9, 30, tzinfo=IST)

    # Start at L3 (index 2): SL=L2 (110), Target=L4 (130)
    mgr = SequentialLevelManager(
        trade_id="T-BUY-1",
        direction=TradeDirection.BUY,
        ladder=ladder,
        initial_level_index=2,
        final_target_rule=FinalTargetRule.EXIT_AT_FINAL_TARGET,
    )
    assert mgr.current_level.price == Decimal("120")
    assert mgr.stop_loss_level.price == Decimal("110")
    assert mgr.target_level.price == Decimal("130")

    # Hit L4 (130) -> current=L4 (130), SL=L3 (120), Target=L5 (140)
    ev1 = mgr.process_price(Decimal("130"), t0, tick_id="tk1")
    assert len(ev1) == 1
    assert ev1[0].event_type == "TARGET_ACHIEVED"
    assert mgr.current_level.price == Decimal("130")
    assert mgr.stop_loss_level.price == Decimal("120")
    assert mgr.target_level.price == Decimal("140")

    # Duplicate tick must be ignored (no duplicate transition)
    ev_dup = mgr.process_price(Decimal("130"), t0, tick_id="tk1")
    assert ev_dup == []

    # Pullback to 125 (above new SL=120) -> SL must NEVER move backwards
    ev_pb = mgr.process_price(Decimal("125"), t0 + timedelta(seconds=1), tick_id="tk2")
    assert ev_pb == []
    assert mgr.stop_loss_level.price == Decimal("120")

    # Gap tick straight to 152 (past L5=140 and L6=150) -> MUST step sequentially, never skipping L5!
    ev_gap = mgr.process_price(Decimal("152"), t0 + timedelta(seconds=2), tick_id="tk3")
    assert len(ev_gap) == 2
    assert ev_gap[0].new_level_price == Decimal("140")
    assert ev_gap[0].new_stop_loss == Decimal("130")
    assert ev_gap[1].new_level_price == Decimal("150")
    assert ev_gap[1].new_stop_loss == Decimal("140")
    assert mgr.target_level.price == Decimal("160")

    # Hit final target L7 (160) -> CLOSED_FINAL_TARGET
    ev_final = mgr.process_price(Decimal("160"), t0 + timedelta(seconds=3), tick_id="tk4")
    assert len(ev_final) == 1
    assert ev_final[0].event_type == "FINAL_TARGET_HIT"
    assert mgr.state == TradeLifecycleState.CLOSED_FINAL_TARGET
    assert mgr.target_level is None
    assert mgr.stop_loss_level.price == Decimal("150")
    assert mgr.transition_count == 4


def test_sell_sequential_progression_and_stop_loss_hit():
    ladder = _make_sample_ladder()  # L1=100..L7=160
    t0 = datetime(2026, 12, 14, 10, 0, tzinfo=IST)

    # SELL starts at L5 (index 4, 140): SL=L6 (150), Target=L4 (130)
    mgr = SequentialLevelManager(
        trade_id="T-SELL-1",
        direction=TradeDirection.SELL,
        ladder=ladder,
        initial_level_index=4,
    )
    assert mgr.current_level.price == Decimal("140")
    assert mgr.stop_loss_level.price == Decimal("150")
    assert mgr.target_level.price == Decimal("130")

    # Drop to 130 -> current=130, SL=140, Target=120
    ev1 = mgr.process_price(Decimal("130"), t0, tick_id="s1")
    assert len(ev1) == 1
    assert mgr.current_level.price == Decimal("130")
    assert mgr.stop_loss_level.price == Decimal("140")
    assert mgr.target_level.price == Decimal("120")

    # Drop to 120 -> current=120, SL=130, Target=110
    ev2 = mgr.process_price(Decimal("120"), t0 + timedelta(seconds=1), tick_id="s2")
    assert len(ev2) == 1
    assert mgr.stop_loss_level.price == Decimal("130")

    # Rebound to 130 -> hits trailed Stop-Loss!
    ev_sl = mgr.process_price(Decimal("130"), t0 + timedelta(seconds=2), tick_id="s3")
    assert len(ev_sl) == 1
    assert ev_sl[0].event_type == "STOP_LOSS_HIT"
    assert mgr.state == TradeLifecycleState.CLOSED_SL


def test_state_serialization_and_restart_recovery():
    ladder = _make_sample_ladder()
    t0 = datetime(2026, 12, 14, 11, 0, tzinfo=IST)
    mgr = SequentialLevelManager("T-REC-1", TradeDirection.BUY, ladder, initial_level_index=2)
    mgr.process_price(Decimal("130"), t0, tick_id="r1")

    snapshot = mgr.to_state_dict()
    recovered = SequentialLevelManager.from_state_dict(snapshot, ladder)
    assert recovered.current_index == mgr.current_index == 3
    assert recovered.stop_loss_index == mgr.stop_loss_index == 2
    assert recovered.target_index == mgr.target_index == 4
    assert recovered.state == TradeLifecycleState.TRAILING
