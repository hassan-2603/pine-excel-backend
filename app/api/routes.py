from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.session import get_db_session
from app.models.entities import (
    ActivePositionRecord,
    AuditLogRecord,
    BrokerAccount,
    DailyPnLRecord,
    EncryptedCredential,
    StopLossHistoryRecord,
    SystemEventRecord,
    TargetHistoryRecord,
    TradeStateTransitionRecord,
    TradingStrategy,
)
from app.schemas.api_schemas import (
    BrokerCredentialsInput,
    BrokerStatusResponse,
    CloneSessionRequest,
    GenerateLevelsRequest,
    ReplayBatchRequest,
    StrategyUpdateRequest,
)
from app.security.encryption import CredentialCipher
from app.services.excel_engine import ExcelSeriesType, ReferencePriceType
from app.services.trading_engine import TradingEngine
from app.services.zebu_auth import ZebuAuthError, ZebuCredentials
from app.services.zebu_market_data import MarketTick

IST = ZoneInfo("Asia/Kolkata")
router = APIRouter(prefix="/api", tags=["trading-platform"])


def get_engine_dep(request: Request) -> TradingEngine:
    return request.app.state.trading_engine


def get_cipher_dep(request: Request) -> CredentialCipher:
    return request.app.state.cipher


# ================= A. MAIN DASHBOARD =================

@router.get("/dashboard")
async def get_dashboard(
    engine: TradingEngine = Depends(get_engine_dep),
    db: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    today = datetime.now(IST).date()
    pnl_row = (
        await db.execute(select(DailyPnLRecord).where(DailyPnLRecord.trading_date == today))
    ).scalar_one_or_none()

    unrealized = Decimal("0")
    for rt in engine.active_trades.values():
        mult = Decimal("1") if rt.direction.value == "BUY" else Decimal("-1")
        unrealized += (rt.current_market_price - rt.entry_price) * mult * Decimal(rt.filled_quantity)

    realized = pnl_row.realized_pnl if pnl_row else Decimal("0")
    total_pnl = realized + unrealized

    funds = {"available_funds": "0.00", "used_margin": "0.00"}
    if engine.zebu_auth.is_connected:
        try:
            lim = await engine.zebu_orders.get_limits()
            funds["available_funds"] = str(lim.get("cash", "0.00"))
            funds["used_margin"] = str(lim.get("marginused", "0.00"))
        except Exception:
            pass

    strat = engine.strategy
    return {
        "broker_connected": engine.zebu_auth.is_connected,
        "ws_connected": engine.market_data.is_connected,
        "trading_engine_status": engine.engine_status,
        "trading_mode": strat.trading_mode if strat else "PAPER",
        "live_trading_globally_enabled": engine.settings.live_trading_enabled,
        "new_entries_stopped": engine.risk_manager.new_entries_stopped,
        "trading_paused": engine.risk_manager.trading_paused,
        "suspended_reason": engine.risk_manager.suspended_reason,
        "market_status": "OPEN" if (engine.pine_engine and engine.pine_engine.is_in_entry_session(datetime.now(IST))) else "CLOSED",
        "selected_instrument": strat.instrument if strat else "NIFTY",
        "selected_expiry": f"{strat.expiry_day}-{strat.expiry_month}-20{strat.expiry_year_2d}" if strat else "",
        "last_spot_price": str(engine.last_spot_price) if engine.last_spot_price else None,
        "bp1": str(engine.pine_engine.bp1) if (engine.pine_engine and engine.pine_engine.bp1) else None,
        "sp1": str(engine.pine_engine.sp1) if (engine.pine_engine and engine.pine_engine.sp1) else None,
        "available_funds": funds["available_funds"],
        "used_margin": funds["used_margin"],
        "open_positions": len(engine.active_trades),
        "realized_pnl": str(realized),
        "unrealized_pnl": str(unrealized),
        "total_daily_pnl": str(total_pnl),
        "today_trade_count": pnl_row.trade_count if pnl_row else 0,
        "server_time_ist": datetime.now(IST).isoformat(),
    }


@router.get("/market/live-indices")
async def get_live_indices(engine: TradingEngine = Depends(get_engine_dep)) -> Dict[str, Any]:
    """Returns live NIFTY & SENSEX LTP, change, and 1-minute OHLC candles for the Dashboard chart."""
    return engine.get_live_indices_snapshot()


# ================= B. EXCEL LEVEL MONITOR =================

@router.post("/levels/generate")
async def generate_levels(
    payload: GenerateLevelsRequest,
    engine: TradingEngine = Depends(get_engine_dep),
) -> Dict[str, Any]:
    try:
        series_type = ExcelSeriesType(payload.series_type)
        ref_type = ReferencePriceType(payload.reference_price_type)
        ls = await engine.set_reference_price_and_generate_levels(
            instrument=payload.instrument,
            reference_price=payload.reference_price,
            negative_reference_price=payload.negative_reference_price,
            series_type=series_type,
            reference_price_type=ref_type,
            trading_date=payload.trading_date,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    return _serialize_level_set(ls, engine)


@router.get("/levels")
async def get_levels(
    instrument: Optional[str] = None,
    series_type: Optional[str] = None,
    engine: TradingEngine = Depends(get_engine_dep),
) -> Dict[str, Any]:
    all_sets = engine.excel_engine.list_all()
    if instrument:
        all_sets = [s for s in all_sets if s.instrument == instrument.upper().strip()]
    if series_type:
        all_sets = [s for s in all_sets if s.series_type.value == series_type]
    return {
        "available_series_types": [s.value for s in ExcelSeriesType],
        "level_sets": [_serialize_level_set(ls, engine) for ls in all_sets],
    }


def _serialize_level_set(ls, engine: TradingEngine) -> Dict[str, Any]:
    spot = engine.last_spot_price
    active_trade = next(
        (rt for rt in engine.active_trades.values() if rt.instrument == ls.instrument and rt.series_type == ls.series_type),
        None,
    )
    active_curr = active_trade.level_manager.current_level.price if active_trade else None
    active_sl = active_trade.level_manager.stop_loss_level.price if active_trade else None
    active_tgt = active_trade.level_manager.target_level.price if (active_trade and active_trade.level_manager.target_level) else None

    def _row(pt) -> Dict[str, Any]:
        dist = str((pt.price - spot).quantize(Decimal("0.01"))) if spot is not None else None
        return {
            "series_name": pt.series_type.value,
            "polarity": pt.polarity,
            "label": pt.label,
            "level_percentage": str((pt.percentage * Decimal("100")).normalize()),
            "raw_multiplier": str(pt.percentage),
            "calculated_price": str(pt.price),
            "sequence_no": pt.sequence_no,
            "current_price_distance": dist,
            "is_current_active_level": active_curr == pt.price,
            "is_current_stop_loss": active_sl == pt.price,
            "is_current_target": active_tgt == pt.price,
        }

    return {
        "instrument": ls.instrument,
        "series_type": ls.series_type.value,
        "reference_price_type": ls.reference_price_type.value,
        "trading_date": ls.trading_date.isoformat(),
        "reference_price_positive": str(ls.reference_price_positive),
        "reference_price_negative": str(ls.reference_price_negative),
        "positive_series": [_row(p) for p in ls.positive_levels],
        "negative_series": [_row(p) for p in ls.negative_levels],
        "unified_ladder": [_row(p) for p in ls.unified_ladder],
    }


# ================= C. ACTIVE TRADE MANAGEMENT =================

@router.get("/trades/active")
async def get_active_trades(
    engine: TradingEngine = Depends(get_engine_dep),
) -> List[Dict[str, Any]]:
    rows = []
    for rt in engine.active_trades.values():
        lm = rt.level_manager
        mult = Decimal("1") if rt.direction.value == "BUY" else Decimal("-1")
        upnl = (rt.current_market_price - rt.entry_price) * mult * Decimal(rt.filled_quantity)
        rows.append(
            {
                "trade_id": rt.trade_id,
                "instrument": rt.instrument,
                "contract_symbol": rt.contract_symbol,
                "direction": rt.direction.value,
                "trading_mode": rt.trading_mode,
                "entry_price": str(rt.entry_price),
                "current_market_price": str(rt.current_market_price),
                "current_level": str(lm.current_level.price),
                "current_level_label": lm.current_level.label,
                "previous_level": str(lm.stop_loss_level.price),
                "active_stop_loss": str(lm.stop_loss_level.price),
                "next_target": str(lm.target_level.price) if lm.target_level else None,
                "final_target": str(lm.final_target_level.price),
                "quantity": rt.quantity,
                "filled_quantity": rt.filled_quantity,
                "unrealized_pnl": str(upnl),
                "status": lm.state.value,
                "transition_count": lm.transition_count,
                "initial_level_index": lm.initial_level_index,
                "current_level_index": lm.current_index,
                "final_target_index": lm.final_target_index,
                "ladder_preview": [
                    {
                        "index": i,
                        "label": pt.label,
                        "price": str(pt.price),
                        "is_current": i == lm.current_index,
                        "is_sl": i == lm.stop_loss_index,
                        "is_target": i == lm.target_index,
                        "is_achieved": (
                            lm.initial_level_index <= i <= lm.current_index
                            if rt.direction.value == "BUY"
                            else lm.current_index <= i <= lm.initial_level_index
                        ),
                    }
                    for i, pt in enumerate(lm.ladder)
                    if abs(i - lm.current_index) <= 4
                ],
            }
        )
    return rows


# ================= D. TRADE HISTORY =================

@router.get("/trades/history")
async def get_trade_history(
    db: AsyncSession = Depends(get_db_session),
) -> List[Dict[str, Any]]:
    trades = (
        await db.execute(select(ActivePositionRecord).order_by(desc(ActivePositionRecord.entry_time)).limit(100))
    ).scalars().all()

    result = []
    for t in trades:
        transitions = (
            await db.execute(
                select(TradeStateTransitionRecord)
                .where(TradeStateTransitionRecord.trade_id == t.trade_id)
                .order_by(TradeStateTransitionRecord.transition_seq)
            )
        ).scalars().all()
        sl_hist = (
            await db.execute(
                select(StopLossHistoryRecord)
                .where(StopLossHistoryRecord.trade_id == t.trade_id)
                .order_by(StopLossHistoryRecord.created_at)
            )
        ).scalars().all()
        tgt_hist = (
            await db.execute(
                select(TargetHistoryRecord)
                .where(TargetHistoryRecord.trade_id == t.trade_id)
                .order_by(TargetHistoryRecord.created_at)
            )
        ).scalars().all()

        gross = t.realized_pnl
        net = gross - t.charges
        result.append(
            {
                "trade_id": t.trade_id,
                "entry_time": t.entry_time.isoformat(),
                "entry_price": str(t.entry_price),
                "exit_time": t.exit_time.isoformat() if t.exit_time else None,
                "exit_price": str(t.exit_price) if t.exit_price else None,
                "direction": t.direction,
                "instrument": t.instrument,
                "contract_symbol": t.contract_symbol,
                "quantity": t.filled_quantity,
                "trading_mode": t.trading_mode,
                "status": t.state,
                "exit_reason": t.exit_reason,
                "gross_pnl": str(gross),
                "charges": str(t.charges),
                "net_pnl": str(net),
                "targets_achieved": [
                    {"level_index": x.achieved_level_index, "price": str(x.achieved_target_price), "at": x.created_at.isoformat()}
                    for x in tgt_hist
                ],
                "sl_transitions": [
                    {"from": str(x.old_stop_loss), "to": str(x.new_stop_loss), "reason": x.reason, "at": x.created_at.isoformat()}
                    for x in sl_hist
                ],
                "transitions_count": len(transitions),
            }
        )
    return result


@router.get("/trades/{trade_id}/journey")
async def get_trade_journey(
    trade_id: str,
    db: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """Returns initial target/SL, ordered steps covered, and per-step + cumulative P&L for a single trade."""
    t = (
        await db.execute(select(ActivePositionRecord).where(ActivePositionRecord.trade_id == trade_id))
    ).scalar_one_or_none()
    if t is None:
        raise HTTPException(status_code=404, detail=f"Trade {trade_id} not found")

    transitions = (
        await db.execute(
            select(TradeStateTransitionRecord)
            .where(TradeStateTransitionRecord.trade_id == trade_id)
            .order_by(TradeStateTransitionRecord.transition_seq)
        )
    ).scalars().all()

    # Reconstruct initial Excel level, initial SL, and initial Target accurately
    from app.services.excel_engine import ExcelCalculationEngine

    initial_level_price = t.current_level_price
    initial_level_label = f"L{t.initial_level_index}"
    initial_stop_loss = t.active_stop_loss
    initial_target = t.next_target

    try:
        series_type = ExcelSeriesType(t.series_type)
        ref_type = (
            ReferencePriceType.OPTION_PREV_CLOSE
            if series_type in (ExcelSeriesType.OPTION_PREMIUM_CORE, ExcelSeriesType.OPTION_PREMIUM_EXTENDED)
            else ReferencePriceType.INDEX_PREV_CLOSE
        )
        ls = ExcelCalculationEngine().generate(
            instrument=t.instrument,
            reference_price=t.reference_price,
            series_type=series_type,
            reference_price_type=ref_type,
            trading_date=t.entry_time.astimezone(IST).date(),
        )
        ladder = ls.unified_ladder
        if 0 <= t.initial_level_index < len(ladder):
            initial_level_price = ladder[t.initial_level_index].price
            initial_level_label = ladder[t.initial_level_index].label
            if t.direction == "BUY":
                if t.initial_level_index + 1 < len(ladder):
                    initial_target = ladder[t.initial_level_index + 1].price
                if t.initial_level_index - 1 >= 0:
                    initial_stop_loss = ladder[t.initial_level_index - 1].price
            else:
                if t.initial_level_index - 1 >= 0:
                    initial_target = ladder[t.initial_level_index - 1].price
                if t.initial_level_index + 1 < len(ladder):
                    initial_stop_loss = ladder[t.initial_level_index + 1].price
    except Exception:
        pass

    # If transitions exist, the very first transition holds the exact initial SL and initial Target
    if transitions:
        initial_stop_loss = transitions[0].old_stop_loss
        if transitions[0].old_target is not None:
            initial_target = transitions[0].old_target

    mult = Decimal("1") if t.direction == "BUY" else Decimal("-1")
    qty = Decimal(t.filled_quantity or t.quantity)

    steps: List[Dict[str, Any]] = [
        {
            "step_no": 0,
            "event_type": "ENTRY",
            "title": "Trade Entry",
            "timestamp": t.entry_time.isoformat(),
            "price": str(t.entry_price),
            "level_price": str(initial_level_price),
            "level_label": initial_level_label,
            "old_stop_loss": None,
            "stop_loss": str(initial_stop_loss),
            "old_target": None,
            "target": str(initial_target) if initial_target is not None else None,
            "step_points": "0.00",
            "step_pnl": "0.00",
            "cumulative_points": "0.00",
            "cumulative_pnl": "0.00",
        }
    ]

    prev_px = t.entry_price
    has_terminal_transition = False

    for tr in transitions:
        step_pts = (tr.trigger_price - prev_px) * mult
        cum_pts = (tr.trigger_price - t.entry_price) * mult
        step_pnl = (step_pts * qty).quantize(Decimal("0.01"))
        cum_pnl = (cum_pts * qty).quantize(Decimal("0.01"))

        if tr.event_type == "TARGET_ACHIEVED":
            title = f"Target #{tr.transition_seq} Hit · SL Trailed"
        elif tr.event_type == "FINAL_TARGET_HIT":
            title = "Final Target Hit"
            has_terminal_transition = True
        elif tr.event_type == "STOP_LOSS_HIT":
            title = "Stop-Loss Hit · Exit"
            has_terminal_transition = True
        else:
            title = tr.event_type.replace("_", " ").title()

        steps.append(
            {
                "step_no": tr.transition_seq,
                "event_type": tr.event_type,
                "title": title,
                "timestamp": tr.created_at.isoformat(),
                "price": str(tr.trigger_price),
                "level_price": str(tr.new_level_price),
                "level_label": f"L{tr.new_level_index}",
                "old_stop_loss": str(tr.old_stop_loss),
                "stop_loss": str(tr.new_stop_loss),
                "old_target": str(tr.old_target) if tr.old_target is not None else None,
                "target": str(tr.new_target) if tr.new_target is not None else None,
                "step_points": str(step_pts.quantize(Decimal("0.01"))),
                "step_pnl": str(step_pnl),
                "cumulative_points": str(cum_pts.quantize(Decimal("0.01"))),
                "cumulative_pnl": str(cum_pnl),
            }
        )
        prev_px = tr.trigger_price

    # Append explicit exit node if trade closed by TIME_SQUARE_OFF or EMERGENCY_EXIT
    if t.exit_time and t.exit_price is not None and not has_terminal_transition:
        step_pts = (t.exit_price - prev_px) * mult
        cum_pts = (t.exit_price - t.entry_price) * mult
        steps.append(
            {
                "step_no": len(steps),
                "event_type": t.exit_reason or "CLOSED",
                "title": (t.exit_reason or "Closed").replace("_", " ").title(),
                "timestamp": t.exit_time.isoformat(),
                "price": str(t.exit_price),
                "level_price": str(t.current_level_price),
                "level_label": f"L{t.current_level_index}",
                "old_stop_loss": str(t.active_stop_loss),
                "stop_loss": str(t.active_stop_loss),
                "old_target": str(t.next_target) if t.next_target is not None else None,
                "target": None,
                "step_points": str(step_pts.quantize(Decimal("0.01"))),
                "step_pnl": str((step_pts * qty).quantize(Decimal("0.01"))),
                "cumulative_points": str(cum_pts.quantize(Decimal("0.01"))),
                "cumulative_pnl": str((cum_pts * qty).quantize(Decimal("0.01"))),
            }
        )

    gross = t.realized_pnl if t.exit_time else t.unrealized_pnl
    net = gross - t.charges
    return {
        "trade_id": t.trade_id,
        "instrument": t.instrument,
        "contract_symbol": t.contract_symbol,
        "direction": t.direction,
        "trading_mode": t.trading_mode,
        "series_type": t.series_type,
        "reference_price": str(t.reference_price),
        "quantity": t.filled_quantity or t.quantity,
        "entry_time": t.entry_time.isoformat(),
        "entry_price": str(t.entry_price),
        "exit_time": t.exit_time.isoformat() if t.exit_time else None,
        "exit_price": str(t.exit_price) if t.exit_price is not None else None,
        "status": t.state,
        "exit_reason": t.exit_reason,
        "initial_level_label": initial_level_label,
        "initial_level_price": str(initial_level_price),
        "initial_stop_loss": str(initial_stop_loss),
        "initial_target": str(initial_target) if initial_target is not None else None,
        "final_target": str(t.final_target),
        "gross_pnl": str(gross),
        "charges": str(t.charges),
        "net_pnl": str(net),
        "steps": steps,
    }


@router.get("/trades/calendar-summary")
async def get_calendar_summary(
    db: AsyncSession = Depends(get_db_session),
) -> List[Dict[str, Any]]:
    """Returns per-day trade count and P&L summary from PostgreSQL for calendar highlighting."""
    rows = (
        await db.execute(select(DailyPnLRecord).order_by(desc(DailyPnLRecord.trading_date)).limit(120))
    ).scalars().all()
    return [
        {
            "date": r.trading_date.isoformat(),
            "realized_pnl": str(r.realized_pnl),
            "charges": str(r.charges),
            "net_pnl": str(r.net_pnl),
            "trade_count": r.trade_count,
        }
        for r in rows
    ]


@router.get("/trades/by-date")
async def get_trades_by_date(
    selected_date: date = Query(..., alias="date"),
    db: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """Fetches all trades and P&L stored in PostgreSQL for the chosen IST calendar date."""
    start_dt = datetime.combine(selected_date, time.min, tzinfo=IST)
    end_dt = start_dt + timedelta(days=1)

    trades = (
        await db.execute(
            select(ActivePositionRecord)
            .where(
                ActivePositionRecord.entry_time >= start_dt,
                ActivePositionRecord.entry_time < end_dt,
            )
            .order_by(desc(ActivePositionRecord.entry_time))
        )
    ).scalars().all()

    pnl_row = (
        await db.execute(select(DailyPnLRecord).where(DailyPnLRecord.trading_date == selected_date))
    ).scalar_one_or_none()

    total_realized = Decimal("0")
    total_unrealized = Decimal("0")
    total_charges = Decimal("0")
    trade_items: List[Dict[str, Any]] = []

    for t in trades:
        total_realized += t.realized_pnl
        total_unrealized += t.unrealized_pnl
        total_charges += t.charges

        tgt_hist = (
            await db.execute(
                select(TargetHistoryRecord)
                .where(TargetHistoryRecord.trade_id == t.trade_id)
                .order_by(TargetHistoryRecord.created_at)
            )
        ).scalars().all()
        sl_hist = (
            await db.execute(
                select(StopLossHistoryRecord)
                .where(StopLossHistoryRecord.trade_id == t.trade_id)
                .order_by(StopLossHistoryRecord.created_at)
            )
        ).scalars().all()

        trade_items.append(
            {
                "trade_id": t.trade_id,
                "entry_time": t.entry_time.isoformat(),
                "exit_time": t.exit_time.isoformat() if t.exit_time else None,
                "instrument": t.instrument,
                "contract_symbol": t.contract_symbol,
                "direction": t.direction,
                "quantity": t.filled_quantity,
                "entry_price": str(t.entry_price),
                "exit_price": str(t.exit_price) if t.exit_price else None,
                "status": t.state,
                "exit_reason": t.exit_reason,
                "realized_pnl": str(t.realized_pnl),
                "unrealized_pnl": str(t.unrealized_pnl),
                "charges": str(t.charges),
                "net_pnl": str(t.realized_pnl - t.charges),
                "targets_hit": [str(x.achieved_target_price) for x in tgt_hist],
                "sl_moves": len(sl_hist),
            }
        )

    day_realized = pnl_row.realized_pnl if pnl_row else total_realized
    day_charges = pnl_row.charges if pnl_row else total_charges
    day_net = (pnl_row.net_pnl if pnl_row else (total_realized - total_charges)) + total_unrealized

    return {
        "date": selected_date.isoformat(),
        "trade_count": len(trade_items),
        "realized_pnl": str(day_realized),
        "unrealized_pnl": str(total_unrealized),
        "charges": str(day_charges),
        "net_pnl": str(day_net),
        "trades": trade_items,
    }


# ================= E. BROKER SETTINGS (ENCRYPTED AT REST) =================

@router.get("/broker/status", response_model=BrokerStatusResponse)
async def get_broker_status(
    engine: TradingEngine = Depends(get_engine_dep),
    cipher: CredentialCipher = Depends(get_cipher_dep),
    db: AsyncSession = Depends(get_db_session),
) -> BrokerStatusResponse:
    acc = (
        await db.execute(select(BrokerAccount).order_by(desc(BrokerAccount.updated_at), desc(BrokerAccount.id)).limit(1))
    ).scalar_one_or_none()
    masked_key = None
    if acc:
        cred = (
            await db.execute(select(EncryptedCredential).where(EncryptedCredential.broker_account_id == acc.id))
        ).scalar_one_or_none()
        if cred:
            try:
                masked_key = cipher.mask(cipher.decrypt(cred.encrypted_base_key))
            except Exception:
                masked_key = "********"
    active_sess = engine.zebu_auth.get_active_session()
    return BrokerStatusResponse(
        broker_name=acc.broker_name if acc else "ZEBU_MAIN",
        client_id=acc.client_id if acc else None,
        user_id_masked=cipher.mask(acc.client_id, visible_tail=3) if acc else None,
        vendor_code=acc.vendor_code if acc else None,
        masked_base_key=masked_key,
        is_connected=active_sess is not None,
        ws_connected=engine.market_data.is_connected,
        last_login_at=acc.last_login_at if acc else None,
        expires_at=active_sess.expires_at if active_sess else (acc.session_expires_at if acc else None),
    )


@router.post("/broker/credentials")
async def save_broker_credentials(
    payload: BrokerCredentialsInput,
    cipher: CredentialCipher = Depends(get_cipher_dep),
    db: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    norm_client_id = payload.client_id.strip()
    norm_vendor_code = payload.vendor_code.strip()
    acc = (
        await db.execute(select(BrokerAccount).where(BrokerAccount.client_id == norm_client_id))
    ).scalar_one_or_none()
    if acc is None:
        acc = BrokerAccount(broker_name=payload.broker_name, client_id=norm_client_id, vendor_code=norm_vendor_code)
        db.add(acc)
        await db.flush()
    else:
        acc.broker_name = payload.broker_name
        acc.vendor_code = norm_vendor_code

    cred = (
        await db.execute(select(EncryptedCredential).where(EncryptedCredential.broker_account_id == acc.id))
    ).scalar_one_or_none()

    enc_pwd = cipher.encrypt(payload.password)
    enc_base = cipher.encrypt(payload.base_key.strip())
    enc_totp = cipher.encrypt(payload.totp_secret.strip())

    if cred is None:
        db.add(
            EncryptedCredential(
                broker_account_id=acc.id,
                encrypted_password=enc_pwd,
                encrypted_base_key=enc_base,
                encrypted_totp_secret=enc_totp,
            )
        )
    else:
        cred.encrypted_password = enc_pwd
        cred.encrypted_base_key = enc_base
        cred.encrypted_totp_secret = enc_totp

    db.add(
        AuditLogRecord(
            actor="USER",
            action="UPDATE_BROKER_CREDENTIALS",
            entity_type="BROKER_ACCOUNT",
            entity_id=payload.client_id,
            payload={"vendor_code": payload.vendor_code},  # Never store secrets in audit logs
        )
    )
    await db.commit()
    return {"status": "saved", "client_id": payload.client_id, "masked_base_key": cipher.mask(payload.base_key)}


@router.post("/broker/connect")
async def connect_broker(
    engine: TradingEngine = Depends(get_engine_dep),
    cipher: CredentialCipher = Depends(get_cipher_dep),
    db: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    acc = (
        await db.execute(select(BrokerAccount).order_by(desc(BrokerAccount.updated_at), desc(BrokerAccount.id)).limit(1))
    ).scalar_one_or_none()
    if not acc:
        raise HTTPException(status_code=400, detail="Save Zebu broker credentials before connecting")
    cred = (
        await db.execute(select(EncryptedCredential).where(EncryptedCredential.broker_account_id == acc.id))
    ).scalar_one_or_none()
    if not cred:
        raise HTTPException(status_code=400, detail="Encrypted credentials not found")

    try:
        session = await engine.zebu_auth.login(
            ZebuCredentials(
                client_id=acc.client_id,
                password=cipher.decrypt(cred.encrypted_password),
                base_key=cipher.decrypt(cred.encrypted_base_key),
                totp_secret=cipher.decrypt(cred.encrypted_totp_secret),
                vendor_code=acc.vendor_code,
            )
        )
    except ZebuAuthError as exc:
        raise HTTPException(status_code=401, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Zebu connection failed: {exc}")

    import json as _json
    acc.is_connected = True
    acc.last_login_at = session.logged_in_at
    acc.session_expires_at = session.expires_at
    cred.encrypted_session_token = cipher.encrypt(
        _json.dumps({"uid": session.client_id, "actid": session.actid, "susertoken": session.susertoken})
    )
    await db.commit()
    await engine.market_data.start()
    feed_info = await engine.sync_live_market_feed()
    return {
        "connected": True,
        "client_id": acc.client_id,
        "logged_in_at": session.logged_in_at.isoformat(),
        "live_feed": feed_info,
    }


@router.post("/broker/disconnect")
async def disconnect_broker(
    engine: TradingEngine = Depends(get_engine_dep),
    db: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    await engine.market_data.stop()
    await engine.zebu_auth.logout()
    acc = (
        await db.execute(select(BrokerAccount).order_by(desc(BrokerAccount.updated_at), desc(BrokerAccount.id)).limit(1))
    ).scalar_one_or_none()
    if acc:
        acc.is_connected = False
        await db.commit()
    return {"connected": False}


@router.post("/broker/test")
async def test_broker_connection(engine: TradingEngine = Depends(get_engine_dep)) -> Dict[str, Any]:
    return await engine.zebu_auth.test_connection()


@router.post("/broker/reconcile")
async def reconcile_broker_now(
    engine: TradingEngine = Depends(get_engine_dep),
    db: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """Runs live broker PositionBook/OrderBook reconciliation against local persisted trades."""
    report = await engine.reconciliation.reconcile_on_startup(db)
    engine.last_reconciliation = report
    engine.reconciliation_complete = report.ok
    if report.ok:
        if engine.risk_manager.suspended_reason and "mismatch" in engine.risk_manager.suspended_reason.lower():
            engine.risk_manager.clear_suspension()
            engine.engine_status = "RUNNING"
    else:
        engine.risk_manager.suspend("; ".join(report.mismatches))
        engine.engine_status = "SUSPENDED"
    return {
        "ok": report.ok,
        "recovered_open_trades": report.recovered_open_trades,
        "broker_positions_checked": report.broker_positions_checked,
        "mismatches": report.mismatches,
    }


@router.post("/broker/clone-session")
async def clone_broker_session(
    payload: CloneSessionRequest,
    engine: TradingEngine = Depends(get_engine_dep),
    cipher: CredentialCipher = Depends(get_cipher_dep),
    db: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    """1-click 'Use Main Website Account' — copies unexpired susertoken without re-calling QuickAuth."""
    src = (
        await db.execute(
            select(BrokerAccount)
            .where(BrokerAccount.broker_name == payload.source_broker_name)
            .order_by(desc(BrokerAccount.updated_at))
            .limit(1)
        )
    ).scalar_one_or_none()
    if not src or not src.is_connected or not src.session_expires_at:
        raise HTTPException(status_code=400, detail=f"No active session found for {payload.source_broker_name}")
    src_cred = (
        await db.execute(select(EncryptedCredential).where(EncryptedCredential.broker_account_id == src.id))
    ).scalar_one_or_none()
    if not src_cred or not src_cred.encrypted_session_token:
        raise HTTPException(status_code=400, detail="No persisted session token available to clone")

    token = cipher.decrypt(src_cred.encrypted_session_token)
    restored = engine.zebu_auth.restore_session(
        client_id=src.client_id,
        actid=src.client_id,
        vendor_code=src.vendor_code,
        susertoken=token,
        logged_in_at=src.last_login_at or datetime.now(IST),
        expires_at=src.session_expires_at,
        broker_name=payload.target_broker_name,
    )
    if not restored:
        raise HTTPException(status_code=401, detail="Source session has expired past 06:00 AM IST")
    await engine.market_data.start()
    feed = await engine.sync_live_market_feed()
    return {
        "cloned": True,
        "broker_name": payload.target_broker_name,
        "user_id_masked": cipher.mask(src.client_id, visible_tail=3),
        "expires_at": restored.expires_at.isoformat(),
        "live_feed": feed,
    }


@router.get("/broker/live-state")
async def get_broker_live_state(engine: TradingEngine = Depends(get_engine_dep)) -> Dict[str, Any]:
    """Returns live Zebu OrderBook and PositionBook strictly from server state."""
    if not engine.zebu_auth.is_connected:
        return {"connected": False, "orders": [], "positions": []}
    try:
        orders = await engine.zebu_orders.get_order_book()
        positions = await engine.zebu_orders.get_positions()
        return {"connected": True, "orders": orders, "positions": positions}
    except Exception as exc:
        return {"connected": False, "orders": [], "positions": [], "error": str(exc)}


# ================= F. STRATEGY SETTINGS =================

@router.get("/strategy")
async def get_strategy(engine: TradingEngine = Depends(get_engine_dep)) -> Dict[str, Any]:
    s = engine.strategy
    if not s:
        raise HTTPException(status_code=404, detail="Strategy not initialized")
    return {
        "id": s.id,
        "name": s.name,
        "instrument": s.instrument,
        "expiry_day": s.expiry_day,
        "expiry_month": s.expiry_month,
        "expiry_year_2d": s.expiry_year_2d,
        "trade_mode": s.trade_mode,
        "target_levels_above": s.target_levels_above,
        "sl_levels_below": s.sl_levels_below,
        "trade_direction": s.trade_direction,
        "lots": s.lots,
        "strike_step": s.strike_step,
        "chart_mode": s.chart_mode,
        "excel_series_type": s.excel_series_type,
        "option_series_type": s.option_series_type,
        "level_tracking_mode": s.level_tracking_mode,
        "final_target_rule": s.final_target_rule,
        "entry_start_time": s.entry_start_time,
        "entry_end_time": s.entry_end_time,
        "square_off_time": s.square_off_time,
        "max_daily_loss": str(s.max_daily_loss),
        "daily_target": str(s.daily_target),
        "max_daily_trades": s.max_daily_trades,
        "max_open_positions": s.max_open_positions,
        "max_position_qty": s.max_position_qty,
        "trading_mode": s.trading_mode,
        "strict_pine_ml_zone": s.strict_pine_ml_zone,
        "use_manual_reference_price": s.use_manual_reference_price,
        "manual_reference_price": str(s.manual_reference_price) if s.manual_reference_price is not None else None,
    }


@router.put("/strategy")
async def update_strategy(
    payload: StrategyUpdateRequest,
    engine: TradingEngine = Depends(get_engine_dep),
    db: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    if not engine.strategy:
        raise HTTPException(status_code=404, detail="Strategy not initialized")

    # Prevent changing level-defining parameters while active trades exist
    updates = payload.model_dump(exclude_none=True)
    if engine.active_trades and any(
        k in updates for k in ("instrument", "excel_series_type", "option_series_type", "level_tracking_mode")
    ):
        raise HTTPException(
            status_code=409,
            detail="Cannot modify instrument or Excel series while active trades are open",
        )
    if updates.get("trading_mode") == "LIVE" and not engine.settings.live_trading_enabled:
        raise HTTPException(
            status_code=403,
            detail="LIVE trading is disabled by server policy (set LIVE_TRADING_ENABLED=true after validation)",
        )

    strat = (
        await db.execute(select(TradingStrategy).where(TradingStrategy.id == engine.strategy.id))
    ).scalar_one()
    for field, val in updates.items():
        setattr(strat, field, val)
    db.add(
        AuditLogRecord(
            actor="USER",
            action="UPDATE_STRATEGY",
            entity_type="STRATEGY",
            entity_id=str(strat.id),
            payload={k: str(v) for k, v in updates.items()},
        )
    )
    await db.commit()
    await db.refresh(strat)
    engine._apply_strategy(strat)
    if strat.use_manual_reference_price and strat.manual_reference_price and strat.manual_reference_price > 0:
        await engine.apply_manual_reference_price(strat.manual_reference_price)
    if engine.zebu_auth.is_connected:
        await engine.sync_live_market_feed()
    return await get_strategy(engine)


# ================= G. EMERGENCY CONTROLS =================

@router.post("/emergency/stop-new-entries")
async def stop_new_entries(engine: TradingEngine = Depends(get_engine_dep)) -> Dict[str, Any]:
    await engine.emergency_stop_new_entries()
    return {"status": "new_entries_stopped"}


@router.post("/emergency/pause")
async def pause_trading(engine: TradingEngine = Depends(get_engine_dep)) -> Dict[str, Any]:
    await engine.emergency_pause()
    return {"status": "paused"}


@router.post("/emergency/resume")
async def resume_trading(engine: TradingEngine = Depends(get_engine_dep)) -> Dict[str, Any]:
    await engine.emergency_resume()
    return {"status": "running"}


@router.post("/emergency/cancel-pending-orders")
async def cancel_pending_orders(engine: TradingEngine = Depends(get_engine_dep)) -> Dict[str, Any]:
    count = await engine.emergency_cancel_pending_orders()
    return {"cancelled_orders": count}


@router.post("/emergency/exit-all")
async def exit_all_positions(engine: TradingEngine = Depends(get_engine_dep)) -> Dict[str, Any]:
    closed = await engine.emergency_exit_all()
    return {"closed_trade_ids": closed}


# ================= H. PAPER REPLAY / TICK SIMULATOR =================

@router.post("/replay/ticks")
async def replay_ticks(
    payload: ReplayBatchRequest,
    engine: TradingEngine = Depends(get_engine_dep),
) -> Dict[str, Any]:
    if engine.strategy and engine.strategy.trading_mode != "PAPER":
        raise HTTPException(status_code=403, detail="Replay ticks are only allowed in PAPER trading mode")

    all_actions: List[Dict[str, Any]] = []
    for idx, item in enumerate(payload.ticks):
        ts = item.timestamp or datetime.now(IST)
        tick = MarketTick(
            exchange="NSE",
            token="REPLAY",
            symbol=item.symbol.upper(),
            ltp=item.price,
            prev_close=None,
            exchange_timestamp=ts,
            tick_id=f"REPLAY-{idx}-{ts.isoformat()}-{item.price}",
        )
        actions = await engine.on_market_tick(tick)
        all_actions.extend(actions)
    return {"processed_ticks": len(payload.ticks), "actions": all_actions}


@router.get("/events")
async def get_system_events(db: AsyncSession = Depends(get_db_session)) -> List[Dict[str, Any]]:
    rows = (
        await db.execute(select(SystemEventRecord).order_by(desc(SystemEventRecord.created_at)).limit(50))
    ).scalars().all()
    return [
        {
            "id": r.id,
            "severity": r.severity,
            "category": r.category,
            "message": r.message,
            "details": r.details,
            "created_at": r.created_at.isoformat(),
        }
        for r in rows
    ]
