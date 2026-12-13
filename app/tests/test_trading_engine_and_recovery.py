from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.database.session import create_all_tables, get_session_factory, init_engine
from app.models.entities import ActivePositionRecord, TradeStateTransitionRecord
from app.security.encryption import CredentialCipher
from app.services.excel_engine import ExcelSeriesType, ReferencePriceType
from app.services.trading_engine import TradingEngine
from app.services.zebu_market_data import MarketTick
from app.websocket.hub import DashboardWebSocketHub

IST = ZoneInfo("Asia/Kolkata")


@pytest_asyncio.fixture
async def db_engine(tmp_path):
    db_file = tmp_path / "test_trading.db"
    init_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}")
    await create_all_tables()
    yield get_session_factory()


async def _setup_engine(session_factory) -> TradingEngine:
    hub = DashboardWebSocketHub()
    engine = TradingEngine(session_factory=session_factory, ws_hub=hub)
    await engine.startup()
    await engine.set_reference_price_and_generate_levels(
        instrument="NIFTY",
        reference_price=Decimal("24833"),
        series_type=ExcelSeriesType.INDEX_SMALL,
        reference_price_type=ReferencePriceType.INDEX_PREV_CLOSE,
        trading_date=date(2026, 12, 14),
    )
    return engine


@pytest.mark.asyncio
async def test_end_to_end_entry_sequential_progression_restart_recovery_and_sl_exit(db_engine):
    engine = await _setup_engine(db_engine)
    t0 = datetime(2026, 12, 14, 9, 30, tzinfo=IST)

    # Tick 1: Price inside PL-1 (24890.1159) .. PL-2 (24927.3654) -> arms BUY at BP1=24927.3654
    await engine.on_market_tick(MarketTick("NSE", "26000", "NIFTY", Decimal("24900"), None, t0, "t1"))
    assert len(engine.active_trades) == 0

    # Tick 2: Breakout to 24928 -> enters BUY trade at PL-2 (24927.3654)
    actions = await engine.on_market_tick(
        MarketTick("NSE", "26000", "NIFTY", Decimal("24928"), None, t0 + timedelta(seconds=10), "t2")
    )
    assert any(a["action"] == "ENTRY_FILLED" for a in actions)
    assert len(engine.active_trades) == 1
    trade_id = next(iter(engine.active_trades.keys()))
    rt = engine.active_trades[trade_id]
    assert rt.level_manager.current_level.price == Decimal("24927.3654")
    assert rt.level_manager.stop_loss_level.price == Decimal("24890.1159")
    assert rt.level_manager.target_level.price == Decimal("24957.165")

    # Tick 3: Hit PL-3 (24957.165) -> trails SL to PL-2 (24927.3654), next target PL-4 (24984.4813)
    actions = await engine.on_market_tick(
        MarketTick("NSE", "26000", "NIFTY", Decimal("24958"), None, t0 + timedelta(seconds=20), "t3")
    )
    assert any(a["action"] == "TARGET_ACHIEVED" for a in actions)
    assert rt.level_manager.stop_loss_level.price == Decimal("24927.3654")
    assert rt.level_manager.target_level.price == Decimal("24984.4813")

    # Duplicate tick must not cause duplicate transition
    dup_actions = await engine.on_market_tick(
        MarketTick("NSE", "26000", "NIFTY", Decimal("24958"), None, t0 + timedelta(seconds=20), "t3")
    )
    assert dup_actions == []

    # SIMULATE SERVER RESTART DURING ACTIVE TRADE
    recovered_engine = TradingEngine(session_factory=db_engine, ws_hub=DashboardWebSocketHub())
    await recovered_engine.startup()
    assert len(recovered_engine.active_trades) == 1
    assert trade_id in recovered_engine.active_trades
    rec_rt = recovered_engine.active_trades[trade_id]
    assert rec_rt.level_manager.current_level.price == Decimal("24957.165")
    assert rec_rt.level_manager.stop_loss_level.price == Decimal("24927.3654")
    assert rec_rt.level_manager.target_level.price == Decimal("24984.4813")

    # Tick 4 on recovered engine: drops to trailed SL (24927) -> closes position!
    close_actions = await recovered_engine.on_market_tick(
        MarketTick("NSE", "26000", "NIFTY", Decimal("24927"), None, t0 + timedelta(seconds=40), "t4")
    )
    assert any(a["action"] == "STOP_LOSS_HIT" for a in close_actions)
    assert len(recovered_engine.active_trades) == 0

    # Verify DB persistence of transitions and closed trade
    async with db_engine() as db:
        pos = (await db.execute(select(ActivePositionRecord).where(ActivePositionRecord.trade_id == trade_id))).scalar_one()
        assert pos.state == "CLOSED_SL"
        assert pos.exit_reason == "STOP_LOSS"
        transitions = (
            await db.execute(select(TradeStateTransitionRecord).where(TradeStateTransitionRecord.trade_id == trade_id))
        ).scalars().all()
        assert len(transitions) == 2


@pytest.mark.asyncio
async def test_partial_fill_and_order_rejection_handling(db_engine):
    engine = await _setup_engine(db_engine)
    t0 = datetime(2026, 12, 14, 9, 45, tzinfo=IST)

    # Reject first entry
    engine.order_manager.paper.set_next_behavior("REJECT")
    await engine.on_market_tick(MarketTick("NSE", "26000", "NIFTY", Decimal("24900"), None, t0, "r1"))
    await engine.on_market_tick(MarketTick("NSE", "26000", "NIFTY", Decimal("24928"), None, t0 + timedelta(seconds=5), "r2"))
    assert len(engine.active_trades) == 0  # Rejected order must never open a position

    # Partial 50% fill on next entry
    engine.order_manager.paper.set_next_behavior("PARTIAL_50")
    await engine.on_market_tick(MarketTick("NSE", "26000", "NIFTY", Decimal("24900"), None, t0 + timedelta(seconds=10), "r3"))
    await engine.on_market_tick(MarketTick("NSE", "26000", "NIFTY", Decimal("24928"), None, t0 + timedelta(seconds=15), "r4"))
    assert len(engine.active_trades) == 1
    rt = next(iter(engine.active_trades.values()))
    assert rt.quantity == 65
    assert rt.filled_quantity == 32  # Exact partial fill tracked


@pytest.mark.asyncio
async def test_time_based_square_off_and_emergency_exit(db_engine):
    engine = await _setup_engine(db_engine)
    t0 = datetime(2026, 12, 14, 14, 0, tzinfo=IST)

    await engine.on_market_tick(MarketTick("NSE", "26000", "NIFTY", Decimal("24900"), None, t0, "sq1"))
    await engine.on_market_tick(MarketTick("NSE", "26000", "NIFTY", Decimal("24928"), None, t0 + timedelta(seconds=5), "sq2"))
    assert len(engine.active_trades) == 1

    # Square-off at 15:15 IST
    t_exit = datetime(2026, 12, 14, 15, 15, tzinfo=IST)
    actions = await engine.on_market_tick(MarketTick("NSE", "26000", "NIFTY", Decimal("24940"), None, t_exit, "sq3"))
    assert any(a["action"] == "TIME_SQUARE_OFF" for a in actions)
    assert len(engine.active_trades) == 0

    # Open another trade and test emergency exit all
    t1 = datetime(2026, 12, 14, 14, 10, tzinfo=IST)
    await engine.on_market_tick(MarketTick("NSE", "26000", "NIFTY", Decimal("24900"), None, t1, "em1"))
    await engine.on_market_tick(MarketTick("NSE", "26000", "NIFTY", Decimal("24928"), None, t1 + timedelta(seconds=5), "em2"))
    assert len(engine.active_trades) == 1

    closed_ids = await engine.emergency_exit_all()
    assert len(closed_ids) == 1
    assert len(engine.active_trades) == 0
    assert engine.risk_manager.new_entries_stopped is True


def test_credential_encryption_and_masking():
    cipher = CredentialCipher("test-secret-master-key-for-unit-tests")
    secret = "MY_ZEBU_BASE_KEY_987654"
    enc = cipher.encrypt(secret)
    assert enc != secret
    assert secret not in enc
    assert cipher.decrypt(enc) == secret
    assert cipher.mask(secret) == "*******************7654"
