from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import get_settings
from app.models.entities import (
    ActivePositionRecord,
    AuditLogRecord,
    BrokerAccount,
    DailyPnLRecord,
    EncryptedCredential,
    ExcelReferencePrice,
    ExecutionRecord,
    GeneratedLevelSeriesRecord,
    OrderRecord,
    StopLossHistoryRecord,
    SystemEventRecord,
    TargetHistoryRecord,
    TradeStateTransitionRecord,
    TradingSignalRecord,
    TradingStrategy,
)
from app.security.encryption import CredentialCipher
from app.services.excel_engine import (
    ExcelCalculationEngine,
    ExcelSeriesType,
    GeneratedLevelSet,
    ReferencePriceType,
)
from app.services.level_manager import (
    FinalTargetRule,
    LevelTransitionEvent,
    SequentialLevelManager,
    TradeDirection,
    TradeLifecycleState,
)
from app.services.order_manager import OrderManager
from app.services.pine_signal_engine import EntrySignal, PineSignalEngine, PineStrategyParams
from app.services.reconciliation import ReconciliationReport, ReconciliationService
from app.services.risk_manager import RiskLimits, RiskManager
from app.services.symbol_master import SymbolMasterService
from app.services.zebu_auth import ZebuAuthService
from app.services.zebu_market_data import MarketTick, ZebuMarketDataService
from app.services.zebu_orders import ZebuOrdersService
from app.websocket.hub import DashboardWebSocketHub

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")


def _parse_hhmm(hhmm: str) -> time:
    parts = hhmm.strip().split(":")
    return time(int(parts[0]), int(parts[1]))


@dataclass
class ActiveTradeRuntime:
    trade_id: str
    instrument: str
    contract_symbol: str
    exchange: str
    direction: TradeDirection
    trading_mode: str
    series_type: ExcelSeriesType
    reference_price: Decimal
    quantity: int
    filled_quantity: int
    entry_price: Decimal
    current_market_price: Decimal
    active_sl_order_id: Optional[str]
    level_manager: SequentialLevelManager


class TradingEngine:
    """
    Core automated trading engine coordinating:
    - ExcelCalculationEngine (all 4 worksheets, isolated index vs option arrays)
    - PineSignalEngine (exact entry signals & option contract resolution)
    - SequentialLevelManager (level-by-level target & trailing SL state machine)
    - OrderManager (Paper + Live Zebu broker execution with verification)
    - RiskManager (mandatory pre-trade & daily loss controls)
    - ReconciliationService (startup DB + broker recovery)
    - PostgreSQL persistence & live WebSocket broadcasts
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        ws_hub: DashboardWebSocketHub,
    ) -> None:
        self.settings = get_settings()
        self.session_factory = session_factory
        self.ws_hub = ws_hub

        self.excel_engine = ExcelCalculationEngine()
        self.symbol_master = SymbolMasterService()
        self.zebu_auth = ZebuAuthService()
        self.zebu_orders = ZebuOrdersService(self.zebu_auth)
        self.market_data = ZebuMarketDataService(self.zebu_auth)
        self.order_manager = OrderManager(self.zebu_orders)
        self.risk_manager = RiskManager()
        self.reconciliation = ReconciliationService(self.zebu_auth, self.zebu_orders)

        self.strategy: Optional[TradingStrategy] = None
        self.pine_engine: Optional[PineSignalEngine] = None
        self.active_trades: Dict[str, ActiveTradeRuntime] = {}
        self.reconciliation_complete: bool = False
        self.last_reconciliation: Optional[ReconciliationReport] = None
        self.engine_status: str = "INITIALIZING"
        self.last_spot_price: Optional[Decimal] = None
        self.last_tick_time: Optional[datetime] = None
        self._had_open_position_prev: bool = False
        self._tick_lock = asyncio.Lock()
        self._monitor_task: Optional[asyncio.Task] = None
        self._last_premarket_reset_date: Optional[date] = None
        # Live 1-minute OHLC candle buffers for dashboard indices (NIFTY & SENSEX)
        self._index_candles: Dict[str, List[Dict[str, Any]]] = {"NIFTY": [], "SENSEX": []}
        self._index_quotes: Dict[str, Dict[str, Any]] = {}

        self.market_data.set_callbacks(
            on_tick=self.on_market_tick,
            on_quote_batch=self._on_quote_batch,
        )

    async def _on_quote_batch(self, batch: List[Dict[str, Any]]) -> None:
        await self.ws_hub.broadcast("quotes_batch", {"quotes": batch})

    async def stop_background_tasks(self) -> None:
        if self._monitor_task is not None:
            self._monitor_task.cancel()
            try:
                await self._monitor_task
            except asyncio.CancelledError:
                pass
            self._monitor_task = None
        await self.market_data.stop()

    async def startup(self, cipher: Optional[CredentialCipher] = None) -> None:
        """
        Loads default strategy, restores any unexpired persisted Zebu session (< 06:00 IST),
        reconciles open positions from DB/broker, and launches fallback monitor & 08:45 IST reset loop.
        """
        async with self.session_factory() as db:
            # 1. Restore unexpired persisted Zebu session automatically on startup
            if cipher is not None:
                acc = (
                    await db.execute(
                        select(BrokerAccount)
                        .where(BrokerAccount.is_connected == True)  # noqa: E712
                        .order_by(desc(BrokerAccount.updated_at), desc(BrokerAccount.id))
                        .limit(1)
                    )
                ).scalar_one_or_none()
                if acc and acc.session_expires_at:
                    exp = (
                        acc.session_expires_at
                        if acc.session_expires_at.tzinfo
                        else acc.session_expires_at.replace(tzinfo=timezone.utc)
                    )
                    if datetime.now(timezone.utc) < exp:
                        cred = (
                            await db.execute(
                                select(EncryptedCredential).where(EncryptedCredential.broker_account_id == acc.id)
                            )
                        ).scalar_one_or_none()
                        if cred and cred.encrypted_session_token:
                            try:
                                raw_sess = cipher.decrypt(cred.encrypted_session_token)
                                uid_val = acc.client_id
                                actid_val = acc.client_id
                                token_val = raw_sess
                                if raw_sess.startswith("{"):
                                    import json as _json
                                    parsed = _json.loads(raw_sess)
                                    uid_val = str(parsed.get("uid") or acc.client_id)
                                    actid_val = str(parsed.get("actid") or uid_val)
                                    token_val = str(parsed.get("susertoken") or "")
                                if token_val:
                                    restored = self.zebu_auth.restore_session(
                                        client_id=uid_val,
                                        actid=actid_val,
                                        vendor_code=acc.vendor_code,
                                        susertoken=token_val,
                                        logged_in_at=acc.last_login_at or datetime.now(timezone.utc),
                                        expires_at=exp,
                                        broker_name=acc.broker_name,
                                    )
                                    if restored:
                                        logger.info("Restored unexpired Zebu session for %s on startup", uid_val)
                            except Exception as exc:
                                logger.warning("Could not restore persisted Zebu session: %s", exc)
                    else:
                        acc.is_connected = False
                        await db.commit()

            # 2. Ensure default strategy exists
            res = await db.execute(select(TradingStrategy).order_by(TradingStrategy.id).limit(1))
            strat = res.scalar_one_or_none()
            if strat is None:
                strat = TradingStrategy(
                    name="DEFAULT_NIFTY_EXCEL_PINE",
                    instrument="NIFTY",
                    expiry_day="19",
                    expiry_month="MAY",
                    expiry_year_2d="26",
                    trade_direction="BUY",
                    lots=1,
                    strike_step=0,
                    chart_mode="INDEX_KA_CHART",
                    excel_series_type=ExcelSeriesType.INDEX_SMALL.value,
                    option_series_type=ExcelSeriesType.OPTION_PREMIUM_EXTENDED.value,
                    level_tracking_mode="UNDERLYING_INDEX",
                    final_target_rule=FinalTargetRule.EXIT_AT_FINAL_TARGET.value,
                    trading_mode="PAPER",  # Non-negotiable: live trading disabled by default
                )
                db.add(strat)
                await db.commit()
                await db.refresh(strat)

            self._apply_strategy(strat)

            # Startup reconciliation before allowing new entries
            report = await self.reconciliation.reconcile_on_startup(db)
            self.last_reconciliation = report
            self.reconciliation_complete = report.ok
            if not report.ok:
                self.risk_manager.suspend("; ".join(report.mismatches))

            # Recover active trades into memory with exact SequentialLevelManager state
            open_states = ("ACTIVE", "TRAILING", "FINAL_TARGET_REACHED")
            open_rows = (
                await db.execute(
                    select(ActivePositionRecord).where(ActivePositionRecord.state.in_(open_states))
                )
            ).scalars().all()

            for row in open_rows:
                series_type = ExcelSeriesType(row.series_type)
                ref_type = (
                    ReferencePriceType.OPTION_PREV_CLOSE
                    if series_type in (ExcelSeriesType.OPTION_PREMIUM_CORE, ExcelSeriesType.OPTION_PREMIUM_EXTENDED)
                    else ReferencePriceType.INDEX_PREV_CLOSE
                )
                level_set = self.excel_engine.generate(
                    instrument=row.instrument,
                    reference_price=row.reference_price,
                    series_type=series_type,
                    reference_price_type=ref_type,
                    trading_date=row.entry_time.astimezone(IST).date(),
                )
                state_dict = {
                    "trade_id": row.trade_id,
                    "direction": row.direction,
                    "initial_level_index": row.initial_level_index,
                    "current_index": row.current_level_index,
                    "stop_loss_index": row.stop_loss_index,
                    "target_index": row.target_index,
                    "final_target_index": row.final_target_index,
                    "final_target_rule": row.final_target_rule,
                    "state": row.state,
                }
                mgr = SequentialLevelManager.from_state_dict(state_dict, level_set.unified_ladder)
                self.active_trades[row.trade_id] = ActiveTradeRuntime(
                    trade_id=row.trade_id,
                    instrument=row.instrument,
                    contract_symbol=row.contract_symbol,
                    exchange=row.exchange,
                    direction=TradeDirection(row.direction),
                    trading_mode=row.trading_mode,
                    series_type=series_type,
                    reference_price=row.reference_price,
                    quantity=row.quantity,
                    filled_quantity=row.filled_quantity,
                    entry_price=row.entry_price,
                    current_market_price=row.current_market_price,
                    active_sl_order_id=row.active_sl_order_id,
                    level_manager=mgr,
                )

            self.engine_status = "RUNNING" if report.ok else "SUSPENDED"

        # If manual reference price is active, generate levels from it immediately on startup
        if (
            self.strategy
            and self.strategy.use_manual_reference_price
            and self.strategy.manual_reference_price
            and self.strategy.manual_reference_price > 0
        ):
            await self.apply_manual_reference_price(self.strategy.manual_reference_price)

        # If Zebu session was restored, start WS feed & re-subscribe active instrument
        if self.zebu_auth.is_connected:
            await self.market_data.start()
            await self.sync_live_market_feed()

        # Start 1-second fallback monitor + 08:45 AM IST pre-market reset loop
        if self._monitor_task is None:
            self._monitor_task = asyncio.create_task(self._background_monitor_loop(), name="engine-monitor-1s")

    async def _background_monitor_loop(self) -> None:
        """1-second fallback monitor for square-off, session expiry, and 08:45 AM IST pre-market reset."""
        while True:
            try:
                await asyncio.sleep(1.0)
                now_ist = datetime.now(IST)
                # Daily 08:45 AM IST pre-market reset
                if now_ist.hour == 8 and now_ist.minute == 45 and self._last_premarket_reset_date != now_ist.date():
                    self._last_premarket_reset_date = now_ist.date()
                    self.market_data.flush_intraday_cache()
                    await self.symbol_master.sync_all()
                    if self.zebu_auth.is_connected:
                        await self.sync_live_market_feed()

                # Auto-check 06:00 AM IST session expiry
                self.zebu_auth.get_active_session()

                # Fallback time-based square-off check even if market ticks go quiet
                if self.pine_engine and self.active_trades and self.pine_engine.is_in_exit_session(now_ist):
                    for trade_id, rt in list(self.active_trades.items()):
                        await self._close_trade(
                            trade_id=trade_id,
                            exit_price=self.last_spot_price or rt.current_market_price,
                            exit_reason="TIME_SQUARE_OFF",
                            final_state=TradeLifecycleState.CLOSED_TIME_EXIT,
                            timestamp=now_ist,
                        )
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("Monitor loop error: %s", exc)

    def _apply_strategy(self, strat: TradingStrategy) -> None:
        self.strategy = strat
        self.risk_manager.limits = RiskLimits(
            max_daily_loss=strat.max_daily_loss,
            daily_target=strat.daily_target,
            max_daily_trades=strat.max_daily_trades,
            max_open_positions=strat.max_open_positions,
            max_position_qty=strat.max_position_qty,
        )
        self.pine_engine = PineSignalEngine(
            PineStrategyParams(
                instrument=strat.instrument,
                trade_direction=strat.trade_direction,
                chart_mode=strat.chart_mode,
                lots=strat.lots,
                strike_step=strat.strike_step,
                expiry_day=strat.expiry_day,
                expiry_month=strat.expiry_month,
                expiry_year_2d=strat.expiry_year_2d,
                entry_start=_parse_hhmm(strat.entry_start_time),
                entry_end=_parse_hhmm(strat.entry_end_time),
                exit_start=_parse_hhmm(strat.square_off_time),
                strict_pine_ml_zone=strat.strict_pine_ml_zone,
            )
        )

    async def set_reference_price_and_generate_levels(
        self,
        *,
        instrument: str,
        reference_price: Decimal,
        series_type: ExcelSeriesType,
        reference_price_type: ReferencePriceType,
        trading_date: Optional[date] = None,
        negative_reference_price: Optional[Decimal] = None,
        source: str = "PREV_CLOSE",
    ) -> GeneratedLevelSet:
        t_date = trading_date or datetime.now(IST).date()
        level_set = self.excel_engine.generate(
            instrument=instrument,
            reference_price=reference_price,
            series_type=series_type,
            reference_price_type=reference_price_type,
            trading_date=t_date,
            negative_reference_price=negative_reference_price,
        )

        # Update Pine ML if this matches the active strategy's instrument & series
        if (
            self.pine_engine
            and instrument.upper().strip() == self.pine_engine.spec.symbol
            and (
                self.strategy is None
                or series_type.value == self.strategy.excel_series_type
            )
        ):
            self.pine_engine.set_previous_day_close(reference_price, t_date)

        # Persist reference price & full generated series for auditing
        async with self.session_factory() as db:
            existing = (
                await db.execute(
                    select(ExcelReferencePrice).where(
                        ExcelReferencePrice.instrument == level_set.instrument,
                        ExcelReferencePrice.reference_price_type == reference_price_type.value,
                        ExcelReferencePrice.trading_date == t_date,
                    )
                )
            ).scalar_one_or_none()

            if existing:
                existing.reference_price_positive = level_set.reference_price_positive
                existing.reference_price_negative = level_set.reference_price_negative
                existing.source = source
                ref_row = existing
            else:
                ref_row = ExcelReferencePrice(
                    instrument=level_set.instrument,
                    reference_price_type=reference_price_type.value,
                    trading_date=t_date,
                    reference_price_positive=level_set.reference_price_positive,
                    reference_price_negative=level_set.reference_price_negative,
                    source=source,
                )
                db.add(ref_row)
            await db.flush()

            for pt in (*level_set.negative_levels, *level_set.positive_levels):
                db.add(
                    GeneratedLevelSeriesRecord(
                        reference_price_id=ref_row.id,
                        instrument=level_set.instrument,
                        series_type=series_type.value,
                        polarity=pt.polarity,
                        sequence_no=pt.sequence_no,
                        percentage=pt.percentage,
                        calculated_price=pt.price,
                        trading_date=t_date,
                    )
                )
            await db.commit()

        await self.ws_hub.broadcast(
            "levels_updated",
            {
                "instrument": level_set.instrument,
                "series_type": series_type.value,
                "reference_price": str(level_set.reference_price_positive),
                "trading_date": t_date.isoformat(),
            },
        )
        return level_set

    async def on_market_tick(self, tick: MarketTick) -> List[Dict[str, Any]]:
        """
        Main real-time tick handler protected by an asyncio.Lock (single-flight guard):
        1. Updates active trades & executes sequential Excel level transitions / SL / Final Target / Time Exit.
        2. Evaluates Pine entry conditions when flat & risk checks pass.
        3. Broadcasts live state over WebSocket.
        """
        async with self._tick_lock:
            return await self._on_market_tick_locked(tick)

    async def _on_market_tick_locked(self, tick: MarketTick) -> List[Dict[str, Any]]:
        if not self.strategy or not self.pine_engine:
            return []

        if tick.symbol.upper() == self.strategy.instrument.upper():
            self.last_spot_price = tick.ltp
        self.last_tick_time = tick.exchange_timestamp
        actions_taken: List[Dict[str, Any]] = []

        # 1. Check time-based square-off for all active trades
        if self.pine_engine.is_in_exit_session(tick.exchange_timestamp) and self.active_trades:
            for trade_id in list(self.active_trades.keys()):
                await self._close_trade(
                    trade_id=trade_id,
                    exit_price=tick.ltp,
                    exit_reason="TIME_SQUARE_OFF",
                    final_state=TradeLifecycleState.CLOSED_TIME_EXIT,
                    timestamp=tick.exchange_timestamp,
                )
                actions_taken.append({"action": "TIME_SQUARE_OFF", "trade_id": trade_id})
            self._had_open_position_prev = False
            return actions_taken

        # 2. Manage active trades through SequentialLevelManager
        for trade_id, runtime in list(self.active_trades.items()):
            if tick.symbol.upper() not in (runtime.instrument.upper(), runtime.contract_symbol.upper()):
                continue

            runtime.current_market_price = tick.ltp
            events = runtime.level_manager.process_price(
                live_price=tick.ltp,
                tick_timestamp=tick.exchange_timestamp,
                tick_id=tick.tick_id,
            )

            await self._update_mark_to_market(runtime)

            for evt in events:
                await self._handle_level_transition(runtime, evt)
                actions_taken.append(
                    {
                        "action": evt.event_type,
                        "trade_id": trade_id,
                        "new_level": str(evt.new_level_price),
                        "new_sl": str(evt.new_stop_loss),
                        "new_target": str(evt.new_target) if evt.new_target else None,
                    }
                )

        # 3. Evaluate Pine entry signal when flat
        has_open = len(self.active_trades) > 0
        if not has_open and tick.symbol.upper() == self.strategy.instrument.upper():
            series_type = ExcelSeriesType(self.strategy.excel_series_type)
            expected_ref_type = (
                ReferencePriceType.OPTION_PREV_CLOSE
                if series_type in (ExcelSeriesType.OPTION_PREMIUM_CORE, ExcelSeriesType.OPTION_PREMIUM_EXTENDED)
                else ReferencePriceType.INDEX_PREV_CLOSE
            )
            try:
                level_set = self.excel_engine.get_active_levels(
                    instrument=self.strategy.instrument,
                    reference_price_type=expected_ref_type,
                    series_type=series_type,
                    expected_trading_date=tick.exchange_timestamp.astimezone(IST).date(),
                )
            except (KeyError, ValueError):
                level_set = None

            if level_set is not None:
                signal = self.pine_engine.on_bar_or_tick(
                    price=tick.ltp,
                    level_set=level_set,
                    timestamp=tick.exchange_timestamp,
                    has_open_position=has_open,
                    had_open_position_prev=self._had_open_position_prev,
                )
                if signal is not None:
                    entered = await self._execute_entry_signal(signal, level_set)
                    if entered:
                        actions_taken.append({"action": "ENTRY_FILLED", "trade_id": entered.trade_id})

        self._had_open_position_prev = len(self.active_trades) > 0

        # Update live 1-minute OHLC candle for NIFTY / SENSEX dashboard charts
        sym_u = tick.symbol.upper()
        latest_candle = None
        if sym_u in ("NIFTY", "SENSEX"):
            latest_candle = self._record_index_tick(sym_u, tick.ltp, tick.prev_close, tick.exchange_timestamp)

        active_mtm = {}
        for tid, rt in self.active_trades.items():
            mult = Decimal("1") if rt.direction == TradeDirection.BUY else Decimal("-1")
            upnl = (rt.current_market_price - rt.entry_price) * mult * Decimal(rt.filled_quantity)
            active_mtm[tid] = {
                "current_market_price": str(rt.current_market_price),
                "unrealized_pnl": str(upnl),
            }

        await self.ws_hub.broadcast(
            "tick",
            {
                "symbol": tick.symbol,
                "ltp": str(tick.ltp),
                "prev_close": str(tick.prev_close) if tick.prev_close is not None else self._index_quotes.get(sym_u, {}).get("prev_close"),
                "timestamp": tick.exchange_timestamp.isoformat(),
                "active_trade_count": len(self.active_trades),
                "bp1": str(self.pine_engine.bp1) if self.pine_engine.bp1 else None,
                "sp1": str(self.pine_engine.sp1) if self.pine_engine.sp1 else None,
                "active_mtm": active_mtm,
                "candle": latest_candle,
            },
        )
        return actions_taken

    def _record_index_tick(
        self,
        symbol: str,
        ltp: Decimal,
        prev_close: Optional[Decimal],
        ts: datetime,
    ) -> Dict[str, Any]:
        px = float(ltp)
        # Floor timestamp to 1-minute bucket (IST-shifted unix seconds for lightweight-charts display)
        ist_dt = ts.astimezone(IST)
        bucket_ts = int(ist_dt.replace(second=0, microsecond=0).timestamp()) + (5 * 3600 + 30 * 60)

        candles = self._index_candles.setdefault(symbol, [])
        if candles and candles[-1]["time"] == bucket_ts:
            c = candles[-1]
            c["high"] = max(c["high"], px)
            c["low"] = min(c["low"], px)
            c["close"] = px
            latest = c
        else:
            latest = {"time": bucket_ts, "open": px, "high": px, "low": px, "close": px}
            candles.append(latest)
            if len(candles) > 400:
                del candles[:-400]

        prev_q = self._index_quotes.get(symbol, {})
        pc = str(prev_close) if (prev_close is not None and prev_close > 0) else prev_q.get("prev_close")
        self._index_quotes[symbol] = {
            "symbol": symbol,
            "ltp": str(ltp),
            "prev_close": pc,
            "updated_at": ist_dt.isoformat(),
        }
        return dict(latest)

    def get_live_indices_snapshot(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        for sym in ("NIFTY", "SENSEX"):
            q = self._index_quotes.get(sym, {})
            ltp_str = q.get("ltp")
            pc_str = q.get("prev_close")
            change = None
            change_pct = None
            if ltp_str and pc_str:
                try:
                    ltp_d = Decimal(ltp_str)
                    pc_d = Decimal(pc_str)
                    if pc_d > 0:
                        diff = ltp_d - pc_d
                        change = str(diff.quantize(Decimal("0.01")))
                        change_pct = str(((diff / pc_d) * Decimal("100")).quantize(Decimal("0.01")))
                except Exception:
                    pass
            out[sym] = {
                "symbol": sym,
                "ltp": ltp_str,
                "prev_close": pc_str,
                "change": change,
                "change_pct": change_pct,
                "updated_at": q.get("updated_at"),
                "candles": list(self._index_candles.get(sym, [])),
            }
        return out

    async def sync_live_market_feed(self) -> Dict[str, Any]:
        """
        Subscribes to the active strategy's live Zebu WebSocket feed and bootstraps
        previous trading day close (ML) + current LTP from Zebu GetQuotes so Excel levels
        and Pine entry triggers are live immediately upon connecting.
        """
        if not self.strategy or not self.zebu_auth.is_connected:
            return {"subscribed": False, "reason": "Broker not connected or strategy missing"}

        from app.services.instrument_specs import resolve_instrument_spec

        spec = resolve_instrument_spec(self.strategy.instrument)
        exch = spec.index_exchange
        token = spec.index_token

        # For MCX instruments without static index tokens, look up active front contract via SearchScrip
        if not token:
            try:
                results = await self.zebu_orders.search_scrip(exch, spec.symbol)
                if results:
                    token = str(results[0].get("token", ""))
            except Exception as exc:
                logger.warning("SearchScrip failed for %s: %s", spec.symbol, exc)

        if not token:
            return {"subscribed": False, "reason": f"Could not resolve Zebu token for {spec.symbol}"}

        await self.market_data.subscribe(exch, token, spec.symbol)

        # Always subscribe BOTH NIFTY (NSE|26000) and SENSEX (BSE|1) for Dashboard live prices & candle charts
        always_indices = [("NSE", "26000", "NIFTY"), ("BSE", "1", "SENSEX")]
        await self.market_data.subscribe_many(always_indices)
        for idx_exch, idx_tok, idx_sym in always_indices:
            try:
                iq = await self.zebu_orders.get_quotes(idx_exch, idx_tok)
                ilp = iq.get("lp")
                ipc = iq.get("c")
                if ilp and Decimal(str(ilp)) > 0:
                    self._record_index_tick(
                        idx_sym,
                        Decimal(str(ilp)),
                        Decimal(str(ipc)) if ipc and Decimal(str(ipc)) > 0 else None,
                        datetime.now(IST),
                    )
            except Exception:
                pass

        bootstrapped_ml = None
        bootstrapped_ltp = None
        try:
            quote = await self.zebu_orders.get_quotes(exch, token)
            prev_close_raw = quote.get("c")
            ltp_raw = quote.get("lp")

            if prev_close_raw and Decimal(str(prev_close_raw)) > 0:
                if (
                    self.strategy.use_manual_reference_price
                    and self.strategy.manual_reference_price
                    and self.strategy.manual_reference_price > 0
                ):
                    ml_val = Decimal(str(self.strategy.manual_reference_price))
                    ml_source = "MANUAL_OVERRIDE"
                else:
                    ml_val = Decimal(str(prev_close_raw))
                    ml_source = "ZEBU_GETQUOTES_PREV_CLOSE"
                bootstrapped_ml = str(ml_val)
                series_type = ExcelSeriesType(self.strategy.excel_series_type)
                ref_type = (
                    ReferencePriceType.OPTION_PREV_CLOSE
                    if series_type in (ExcelSeriesType.OPTION_PREMIUM_CORE, ExcelSeriesType.OPTION_PREMIUM_EXTENDED)
                    else ReferencePriceType.INDEX_PREV_CLOSE
                )
                await self.set_reference_price_and_generate_levels(
                    instrument=spec.symbol,
                    reference_price=ml_val,
                    series_type=series_type,
                    reference_price_type=ref_type,
                    source=ml_source,
                )

            if ltp_raw and Decimal(str(ltp_raw)) > 0:
                ltp_val = Decimal(str(ltp_raw))
                bootstrapped_ltp = str(ltp_val)
                now_ist = datetime.now(IST)
                await self.market_data.inject_tick(
                    MarketTick(
                        exchange=exch,
                        token=token,
                        symbol=spec.symbol,
                        ltp=ltp_val,
                        prev_close=Decimal(str(prev_close_raw)) if prev_close_raw else None,
                        exchange_timestamp=now_ist,
                        tick_id=f"BOOTSTRAP|{exch}|{token}|{now_ist.isoformat()}|{ltp_val}",
                    )
                )
        except Exception as exc:
            logger.warning("GetQuotes bootstrap failed for %s|%s: %s", exch, token, exc)

        return {
            "subscribed": True,
            "exchange": exch,
            "token": token,
            "symbol": spec.symbol,
            "bootstrapped_ml": bootstrapped_ml,
            "bootstrapped_ltp": bootstrapped_ltp,
        }

    async def apply_manual_reference_price(self, manual_price: Decimal) -> GeneratedLevelSet:
        """Generates active Excel levels and resets Pine ML strictly from the user's manual reference price."""
        assert self.strategy is not None
        series_type = ExcelSeriesType(self.strategy.excel_series_type)
        ref_type = (
            ReferencePriceType.OPTION_PREV_CLOSE
            if series_type in (ExcelSeriesType.OPTION_PREMIUM_CORE, ExcelSeriesType.OPTION_PREMIUM_EXTENDED)
            else ReferencePriceType.INDEX_PREV_CLOSE
        )
        return await self.set_reference_price_and_generate_levels(
            instrument=self.strategy.instrument,
            reference_price=Decimal(str(manual_price)),
            series_type=series_type,
            reference_price_type=ref_type,
            source="MANUAL_OVERRIDE",
        )

    async def _execute_entry_signal(
        self,
        signal: EntrySignal,
        index_level_set: GeneratedLevelSet,
    ) -> Optional[ActiveTradeRuntime]:
        assert self.strategy is not None
        today = signal.timestamp.astimezone(IST).date()

        async with self.session_factory() as db:
            # Persist signal
            sig_row = TradingSignalRecord(
                strategy_id=self.strategy.id,
                instrument=signal.instrument,
                option_symbol=signal.option_symbol,
                direction=signal.direction,
                signal_price=signal.signal_price,
                spot_price=signal.spot_price,
                zone_name=signal.zone_name,
                status="GENERATED",
            )
            db.add(sig_row)
            await db.flush()

            # Query daily stats for risk check
            pnl_row = (
                await db.execute(select(DailyPnLRecord).where(DailyPnLRecord.trading_date == today))
            ).scalar_one_or_none()
            daily_pnl = pnl_row.net_pnl if pnl_row else Decimal("0")
            today_trades = pnl_row.trade_count if pnl_row else 0

            dedup_key = f"{signal.instrument}|{signal.direction}|{signal.signal_price}|{today.isoformat()}"
            decision = self.risk_manager.check_new_entry(
                trading_mode=self.strategy.trading_mode,
                live_trading_globally_enabled=self.settings.live_trading_enabled,
                broker_connected=self.zebu_auth.is_connected,
                market_data_fresh=True,  # Current tick just arrived
                reconciliation_complete=self.reconciliation_complete,
                current_daily_pnl=daily_pnl,
                today_trade_count=today_trades,
                open_position_count=len(self.active_trades),
                requested_qty=signal.order_quantity,
                spot_price=signal.spot_price,
                dedup_key=dedup_key,
            )

            if not decision.allowed:
                sig_row.status = f"BLOCKED: {decision.reason[:18]}"
                db.add(
                    SystemEventRecord(
                        severity="WARNING",
                        category="RISK_BLOCK",
                        message=f"Entry blocked: {decision.reason}",
                        details={"symbol": signal.option_symbol, "direction": signal.direction},
                    )
                )
                await db.commit()
                return None

            self.risk_manager.mark_entry_in_flight(dedup_key)
            trade_id = f"TRD-{uuid.uuid4().hex[:10].upper()}"
            client_oid = f"ENT-{trade_id}"

            try:
                order_res = await self.order_manager.place_entry_order(
                    client_order_id=client_oid,
                    trading_mode=self.strategy.trading_mode,
                    exchange=signal.exchange_segment,
                    tradingsymbol=signal.option_symbol,
                    transaction_type=signal.order_transaction_type,
                    quantity=signal.order_quantity,
                    market_price=signal.spot_price,
                )

                ord_row = OrderRecord(
                    client_order_id=client_oid,
                    broker_order_id=order_res.broker_order_id,
                    trade_id=trade_id,
                    exchange=signal.exchange_segment,
                    tradingsymbol=signal.option_symbol,
                    transaction_type=signal.order_transaction_type,
                    order_purpose="ENTRY",
                    quantity=signal.order_quantity,
                    filled_quantity=order_res.filled_quantity,
                    average_fill_price=order_res.average_price,
                    status=order_res.status,
                    reject_reason=order_res.reject_reason,
                    trading_mode=self.strategy.trading_mode,
                )
                db.add(ord_row)
                await db.flush()

                if order_res.filled_quantity <= 0 or order_res.status in ("REJECTED", "CANCELLED"):
                    sig_row.status = order_res.status
                    await db.commit()
                    return None

                fill_price = order_res.average_price or signal.spot_price
                db.add(
                    ExecutionRecord(
                        order_id=ord_row.id,
                        trade_id=trade_id,
                        broker_fill_id=order_res.broker_order_id,
                        fill_quantity=order_res.filled_quantity,
                        fill_price=fill_price,
                    )
                )

                # Determine starting level in Excel ladder + configured Target Levels Above & SL Levels Below
                direction_enum = TradeDirection(signal.direction)
                start_idx = SequentialLevelManager.find_starting_level_index(
                    index_level_set.unified_ladder,
                    signal.signal_price,
                    direction_enum,
                )
                tgt_steps = max(1, int(self.strategy.target_levels_above or 2))
                sl_steps = max(1, int(self.strategy.sl_levels_below or 1))
                final_idx = (
                    min(start_idx + tgt_steps, len(index_level_set.unified_ladder) - 1)
                    if direction_enum == TradeDirection.BUY
                    else max(start_idx - tgt_steps, 0)
                )
                level_mgr = SequentialLevelManager(
                    trade_id=trade_id,
                    direction=direction_enum,
                    ladder=index_level_set.unified_ladder,
                    initial_level_index=start_idx,
                    final_target_rule=FinalTargetRule(self.strategy.final_target_rule),
                    final_target_index=final_idx,
                    sl_levels_below=sl_steps,
                )

                # Place initial protective stop-loss order
                sl_oid = await self.order_manager.place_or_update_stop_loss_order(
                    trading_mode=self.strategy.trading_mode,
                    existing_sl_order_id=None,
                    client_order_id=f"SL-{trade_id}-0",
                    exchange=signal.exchange_segment,
                    tradingsymbol=signal.option_symbol,
                    exit_transaction_type="S",
                    quantity=order_res.filled_quantity,
                    trigger_price=level_mgr.stop_loss_level.price,
                )

                pos_row = ActivePositionRecord(
                    trade_id=trade_id,
                    strategy_id=self.strategy.id,
                    instrument=signal.instrument,
                    contract_symbol=signal.option_symbol,
                    exchange=signal.exchange_segment,
                    direction=signal.direction,
                    trading_mode=self.strategy.trading_mode,
                    series_type=index_level_set.series_type.value,
                    reference_price=index_level_set.reference_price_positive,
                    quantity=signal.order_quantity,
                    filled_quantity=order_res.filled_quantity,
                    entry_price=fill_price,
                    current_market_price=fill_price,
                    initial_level_index=level_mgr.initial_level_index,
                    current_level_index=level_mgr.current_index,
                    stop_loss_index=level_mgr.stop_loss_index,
                    target_index=level_mgr.target_index,
                    final_target_index=level_mgr.final_target_index,
                    current_level_price=level_mgr.current_level.price,
                    previous_level_price=level_mgr.stop_loss_level.price,
                    active_stop_loss=level_mgr.stop_loss_level.price,
                    next_target=level_mgr.target_level.price if level_mgr.target_level else None,
                    final_target=level_mgr.final_target_level.price,
                    final_target_rule=level_mgr.final_target_rule.value,
                    active_sl_order_id=sl_oid,
                    state=level_mgr.state.value,
                    entry_time=signal.timestamp,
                )
                db.add(pos_row)

                if pnl_row is None:
                    pnl_row = DailyPnLRecord(trading_date=today, trade_count=1)
                    db.add(pnl_row)
                else:
                    pnl_row.trade_count += 1

                sig_row.status = "FILLED"
                await db.commit()

                runtime = ActiveTradeRuntime(
                    trade_id=trade_id,
                    instrument=signal.instrument,
                    contract_symbol=signal.option_symbol,
                    exchange=signal.exchange_segment,
                    direction=direction_enum,
                    trading_mode=self.strategy.trading_mode,
                    series_type=index_level_set.series_type,
                    reference_price=index_level_set.reference_price_positive,
                    quantity=signal.order_quantity,
                    filled_quantity=order_res.filled_quantity,
                    entry_price=fill_price,
                    current_market_price=fill_price,
                    active_sl_order_id=sl_oid,
                    level_manager=level_mgr,
                )
                self.active_trades[trade_id] = runtime
                await self.ws_hub.broadcast("trade_opened", level_mgr.to_state_dict())
                return runtime
            finally:
                self.risk_manager.release_entry_in_flight(dedup_key)

    async def _handle_level_transition(
        self,
        runtime: ActiveTradeRuntime,
        evt: LevelTransitionEvent,
    ) -> None:
        async with self.session_factory() as db:
            db.add(
                TradeStateTransitionRecord(
                    trade_id=evt.trade_id,
                    transition_seq=evt.transition_seq,
                    event_type=evt.event_type,
                    trigger_price=evt.trigger_price,
                    previous_level_index=evt.previous_level_index,
                    new_level_index=evt.new_level_index,
                    previous_level_price=evt.previous_level_price,
                    new_level_price=evt.new_level_price,
                    old_stop_loss=evt.old_stop_loss,
                    new_stop_loss=evt.new_stop_loss,
                    old_target=evt.old_target,
                    new_target=evt.new_target,
                    created_at=evt.timestamp,
                )
            )

            if evt.event_type in ("TARGET_ACHIEVED", "FINAL_TARGET_HIT"):
                db.add(
                    TargetHistoryRecord(
                        trade_id=evt.trade_id,
                        achieved_level_index=evt.new_level_index,
                        achieved_target_price=evt.new_level_price,
                        next_target_price=evt.new_target,
                        created_at=evt.timestamp,
                    )
                )

                # Update protective SL order on broker safely
                new_sl_oid = await self.order_manager.place_or_update_stop_loss_order(
                    trading_mode=runtime.trading_mode,
                    existing_sl_order_id=runtime.active_sl_order_id,
                    client_order_id=f"SL-{runtime.trade_id}-{evt.transition_seq}",
                    exchange=runtime.exchange,
                    tradingsymbol=runtime.contract_symbol,
                    exit_transaction_type="S",
                    quantity=runtime.filled_quantity,
                    trigger_price=evt.new_stop_loss,
                )
                runtime.active_sl_order_id = new_sl_oid

                db.add(
                    StopLossHistoryRecord(
                        trade_id=evt.trade_id,
                        old_stop_loss=evt.old_stop_loss,
                        new_stop_loss=evt.new_stop_loss,
                        broker_order_id=new_sl_oid,
                        reason=evt.event_type,
                        created_at=evt.timestamp,
                    )
                )

            pos_row = (
                await db.execute(
                    select(ActivePositionRecord).where(ActivePositionRecord.trade_id == runtime.trade_id)
                )
            ).scalar_one_or_none()
            if pos_row:
                lm = runtime.level_manager
                pos_row.current_level_index = lm.current_index
                pos_row.stop_loss_index = lm.stop_loss_index
                pos_row.target_index = lm.target_index
                pos_row.current_level_price = lm.current_level.price
                pos_row.previous_level_price = lm.stop_loss_level.price
                pos_row.active_stop_loss = lm.stop_loss_level.price
                pos_row.next_target = lm.target_level.price if lm.target_level else None
                pos_row.active_sl_order_id = runtime.active_sl_order_id
                pos_row.state = lm.state.value
                pos_row.transition_count = lm.transition_count
            await db.commit()

        await self.ws_hub.broadcast("level_transition", runtime.level_manager.to_state_dict())

        # Execute exit if SL hit or Final Target closed
        if evt.event_type == "STOP_LOSS_HIT":
            await self._close_trade(
                trade_id=runtime.trade_id,
                exit_price=evt.trigger_price,
                exit_reason="STOP_LOSS",
                final_state=TradeLifecycleState.CLOSED_SL,
                timestamp=evt.timestamp,
            )
        elif (
            evt.event_type == "FINAL_TARGET_HIT"
            and runtime.level_manager.final_target_rule == FinalTargetRule.EXIT_AT_FINAL_TARGET
        ):
            await self._close_trade(
                trade_id=runtime.trade_id,
                exit_price=evt.trigger_price,
                exit_reason="FINAL_TARGET",
                final_state=TradeLifecycleState.CLOSED_FINAL_TARGET,
                timestamp=evt.timestamp,
            )

    async def _update_mark_to_market(self, runtime: ActiveTradeRuntime) -> None:
        mult = Decimal("1") if runtime.direction == TradeDirection.BUY else Decimal("-1")
        unrealized = (runtime.current_market_price - runtime.entry_price) * mult * Decimal(runtime.filled_quantity)
        async with self.session_factory() as db:
            pos_row = (
                await db.execute(
                    select(ActivePositionRecord).where(ActivePositionRecord.trade_id == runtime.trade_id)
                )
            ).scalar_one_or_none()
            if pos_row:
                pos_row.current_market_price = runtime.current_market_price
                pos_row.unrealized_pnl = unrealized
                await db.commit()

    async def _close_trade(
        self,
        *,
        trade_id: str,
        exit_price: Decimal,
        exit_reason: str,
        final_state: TradeLifecycleState,
        timestamp: Optional[datetime] = None,
    ) -> None:
        runtime = self.active_trades.pop(trade_id, None)
        if runtime is None:
            return

        ts = timestamp or datetime.now(IST)
        client_oid = f"EXT-{trade_id}-{uuid.uuid4().hex[:6].upper()}"
        exit_res = await self.order_manager.place_exit_order(
            client_order_id=client_oid,
            trading_mode=runtime.trading_mode,
            exchange=runtime.exchange,
            tradingsymbol=runtime.contract_symbol,
            exit_transaction_type="S",
            quantity=runtime.filled_quantity,
            market_price=exit_price,
            existing_sl_order_id=runtime.active_sl_order_id,
        )

        actual_exit_px = exit_res.average_price or exit_price
        mult = Decimal("1") if runtime.direction == TradeDirection.BUY else Decimal("-1")
        realized = (actual_exit_px - runtime.entry_price) * mult * Decimal(runtime.filled_quantity)

        async with self.session_factory() as db:
            ord_row = OrderRecord(
                client_order_id=client_oid,
                broker_order_id=exit_res.broker_order_id,
                trade_id=trade_id,
                exchange=runtime.exchange,
                tradingsymbol=runtime.contract_symbol,
                transaction_type="S",
                order_purpose=exit_reason,
                quantity=runtime.filled_quantity,
                filled_quantity=exit_res.filled_quantity,
                average_fill_price=actual_exit_px,
                status=exit_res.status,
                trading_mode=runtime.trading_mode,
            )
            db.add(ord_row)
            await db.flush()

            db.add(
                ExecutionRecord(
                    order_id=ord_row.id,
                    trade_id=trade_id,
                    broker_fill_id=exit_res.broker_order_id,
                    fill_quantity=exit_res.filled_quantity,
                    fill_price=actual_exit_px,
                    executed_at=ts,
                )
            )

            pos_row = (
                await db.execute(
                    select(ActivePositionRecord).where(ActivePositionRecord.trade_id == trade_id)
                )
            ).scalar_one_or_none()
            if pos_row:
                pos_row.exit_price = actual_exit_px
                pos_row.current_market_price = actual_exit_px
                pos_row.state = final_state.value
                pos_row.exit_reason = exit_reason
                pos_row.exit_time = ts
                pos_row.realized_pnl = realized
                pos_row.unrealized_pnl = Decimal("0")

            t_date = ts.astimezone(IST).date()
            pnl_row = (
                await db.execute(select(DailyPnLRecord).where(DailyPnLRecord.trading_date == t_date))
            ).scalar_one_or_none()
            if pnl_row is None:
                pnl_row = DailyPnLRecord(
                    trading_date=t_date,
                    realized_pnl=realized,
                    net_pnl=realized,
                    trade_count=1,
                )
                db.add(pnl_row)
            else:
                pnl_row.realized_pnl += realized
                pnl_row.net_pnl = pnl_row.realized_pnl - pnl_row.charges

            await db.commit()

        await self.ws_hub.broadcast(
            "trade_closed",
            {
                "trade_id": trade_id,
                "exit_price": str(actual_exit_px),
                "exit_reason": exit_reason,
                "realized_pnl": str(realized),
            },
        )

    # ================= Emergency Controls =================

    async def emergency_stop_new_entries(self, actor: str = "USER") -> None:
        self.risk_manager.new_entries_stopped = True
        await self._audit(actor, "STOP_NEW_ENTRIES", "ENGINE", "GLOBAL", {})

    async def emergency_pause(self, actor: str = "USER") -> None:
        self.risk_manager.trading_paused = True
        self.engine_status = "PAUSED"
        await self._audit(actor, "PAUSE_TRADING", "ENGINE", "GLOBAL", {})

    async def emergency_resume(self, actor: str = "USER") -> None:
        self.risk_manager.clear_suspension()
        self.engine_status = "RUNNING"
        await self._audit(actor, "RESUME_TRADING", "ENGINE", "GLOBAL", {})

    async def emergency_cancel_pending_orders(self, actor: str = "USER") -> int:
        cancelled = 0
        for rt in self.active_trades.values():
            if rt.active_sl_order_id:
                await self.order_manager.cancel_order(rt.trading_mode, rt.active_sl_order_id)
                rt.active_sl_order_id = None
                cancelled += 1
        await self._audit(actor, "CANCEL_PENDING_ORDERS", "ENGINE", "GLOBAL", {"cancelled": cancelled})
        return cancelled

    async def emergency_exit_all(self, actor: str = "USER") -> List[str]:
        closed_ids: List[str] = []
        for trade_id, rt in list(self.active_trades.items()):
            px = self.last_spot_price or rt.current_market_price
            await self._close_trade(
                trade_id=trade_id,
                exit_price=px,
                exit_reason="EMERGENCY_EXIT",
                final_state=TradeLifecycleState.CLOSED_EMERGENCY,
            )
            closed_ids.append(trade_id)
        self.risk_manager.new_entries_stopped = True
        await self._audit(actor, "EMERGENCY_EXIT_ALL", "ENGINE", "GLOBAL", {"closed": closed_ids})
        return closed_ids

    async def _audit(self, actor: str, action: str, entity_type: str, entity_id: str, payload: dict) -> None:
        async with self.session_factory() as db:
            db.add(
                AuditLogRecord(
                    actor=actor,
                    action=action,
                    entity_type=entity_type,
                    entity_id=entity_id,
                    payload=payload,
                )
            )
            await db.commit()
