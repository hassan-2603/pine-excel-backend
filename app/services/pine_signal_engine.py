from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from typing import Optional, Sequence
from zoneinfo import ZoneInfo

from app.services.excel_engine import GeneratedLevelSet
from app.services.instrument_specs import (
    build_zebu_option_symbol,
    calculate_option_strike,
    resolve_instrument_spec,
)

IST = ZoneInfo("Asia/Kolkata")


@dataclass(frozen=True)
class PineStrategyParams:
    instrument: str
    trade_direction: str = "BUY"  # "BUY", "SELL", or "BOTH"
    chart_mode: str = "INDEX_KA_CHART"
    lots: int = 1
    strike_step: int = 0  # 0=ATM, +1=OTM, -1=ITM
    expiry_day: str = "19"
    expiry_month: str = "MAY"
    expiry_year_2d: str = "26"
    want_entry_session: bool = True
    entry_start: time = time(9, 15)
    entry_end: time = time(15, 15)
    want_exit_session: bool = True
    exit_start: time = time(15, 15)
    exit_end: time = time(16, 40)
    # Exact Pine FUN() leaves ML < close < PL[0] unhandled; toggleable for transparency
    strict_pine_ml_zone: bool = True


@dataclass(frozen=True)
class PineZoneResult:
    bp: Optional[Decimal]
    sp: Optional[Decimal]
    zone_name: str  # "RL_SIDE", "ML_ZONE", "PL_SIDE", "ML_TO_PL0_GAP", "OUT_OF_RANGE"


@dataclass(frozen=True)
class EntrySignal:
    direction: str  # "BUY" or "SELL"
    signal_price: Decimal  # Triggered BP1 or SP1
    spot_price: Decimal
    instrument: str
    exchange_segment: str
    option_symbol: str
    option_type: str  # "CE" or "PE"
    option_strike: int
    order_quantity: int
    order_transaction_type: str  # "B" (Pine BX buys CE on BUY_CON and buys PE on SELL_CON)
    timestamp: datetime
    zone_name: str


class PineSignalEngine:
    """
    Independent backend implementation of GAURAV_SIR_EXCEL_MODIFICATION_005.
    Determines WHEN and in WHICH DIRECTION to enter a trade, plus option contract selection.
    Post-entry SL/Target management is delegated to SequentialLevelManager.
    """

    def __init__(self, params: PineStrategyParams) -> None:
        self.params = params
        self.spec = resolve_instrument_spec(params.instrument)
        self.current_trading_date: Optional[date] = None
        self.ml: Optional[Decimal] = None

        # Latched Pine variables (updated only when flat: POS == 0 and POS[1] == 0)
        self.bp1: Optional[Decimal] = None
        self.sp1: Optional[Decimal] = None
        self.last_zone: str = "UNINITIALIZED"
        self.pending_buy_armed: bool = False
        self.pending_sell_armed: bool = False
        self._prev_close: Optional[Decimal] = None

    def set_previous_day_close(self, prev_close: Decimal, trading_date: date) -> None:
        """Equivalent to: if DOMS: ML := close[1]"""
        if prev_close <= 0:
            raise ValueError("Previous day close (ML) must be positive")
        self.ml = Decimal(str(prev_close))
        self.current_trading_date = trading_date
        self.bp1 = None
        self.sp1 = None
        self.pending_buy_armed = False
        self.pending_sell_armed = False

    def is_in_entry_session(self, dt: datetime) -> bool:
        if not self.params.want_entry_session:
            return True
        t = dt.astimezone(IST).time()
        return self.params.entry_start <= t < self.params.entry_end

    def is_in_exit_session(self, dt: datetime) -> bool:
        if not self.params.want_exit_session:
            return False
        t = dt.astimezone(IST).time()
        return self.params.exit_start <= t <= self.params.exit_end

    def evaluate_fun(self, close_price: Decimal, level_set: GeneratedLevelSet) -> PineZoneResult:
        """
        Exact translation of Pine FUN():
        - RL Side: for i in 0..len(RL)-2: upper=RL[i], lower=RL[i+1]; if upper > close > lower -> BP=upper, SP=lower
        - ML Zone: if ML > close > RL[0] -> BP=ML, SP=RL[0]
        - PL Side: for i in 0..len(PL)-2: upper=PL[i+1], lower=PL[i]; if upper > close > lower -> BP=upper, SP=lower
        """
        close = Decimal(str(close_price))
        ml = level_set.reference_price_positive
        rl = [pt.price for pt in level_set.negative_levels]
        pl = [pt.price for pt in level_set.positive_levels]

        bp: Optional[Decimal] = None
        sp: Optional[Decimal] = None
        zone_name = "OUT_OF_RANGE"

        # 1. RL Side
        for i in range(len(rl) - 1):
            upper = rl[i]
            lower = rl[i + 1]
            if upper > close > lower:
                bp = upper
                sp = lower
                zone_name = f"RL_SIDE[{i}]"

        # 2. ML Zone
        if len(rl) > 0 and len(pl) > 1:
            if ml > close > rl[0]:
                bp = ml
                sp = rl[0]
                zone_name = "ML_ZONE"
            elif not self.params.strict_pine_ml_zone and pl[0] > close > ml:
                bp = pl[0]
                sp = ml
                zone_name = "ML_TO_PL0_ZONE"

        # 3. PL Side
        for i in range(len(pl) - 1):
            upper = pl[i + 1]
            lower = pl[i]
            if upper > close > lower:
                bp = upper
                sp = lower
                zone_name = f"PL_SIDE[{i}]"

        return PineZoneResult(bp=bp, sp=sp, zone_name=zone_name)

    def on_bar_or_tick(
        self,
        price: Decimal,
        level_set: GeneratedLevelSet,
        timestamp: datetime,
        has_open_position: bool,
        had_open_position_prev: bool = False,
    ) -> Optional[EntrySignal]:
        """
        Evaluates Pine entry conditions on live market price:
        1. If flat (POS == 0 and POS[1] == 0), updates latched BP1/SP1 from FUN().
        2. Checks BUY_CON / SELL_CON and session filters.
        3. Triggers stop-entry when price crosses BP1 (upward for BUY) or SP1 (downward for SELL).
        """
        px = Decimal(str(price))
        in_entry = self.is_in_entry_session(timestamp)
        in_exit = self.is_in_exit_session(timestamp)

        # Check trigger against previously armed stop-entry levels BEFORE re-latching
        triggered_signal: Optional[EntrySignal] = None
        if not has_open_position and in_entry and not in_exit:
            if (
                self.pending_buy_armed
                and self.bp1 is not None
                and self.params.trade_direction in ("BUY", "BOTH")
                and px >= self.bp1
            ):
                triggered_signal = self._build_entry_signal("BUY", self.bp1, px, timestamp)
                self.pending_buy_armed = False
                self.pending_sell_armed = False
                self._prev_close = px
                return triggered_signal

            if (
                self.pending_sell_armed
                and self.sp1 is not None
                and self.params.trade_direction in ("SELL", "BOTH")
                and px <= self.sp1
            ):
                triggered_signal = self._build_entry_signal("SELL", self.sp1, px, timestamp)
                self.pending_buy_armed = False
                self.pending_sell_armed = False
                self._prev_close = px
                return triggered_signal

        # Latch new BP1 / SP1 when flat
        if not has_open_position and not had_open_position_prev:
            zone = self.evaluate_fun(px, level_set)
            if zone.bp is not None:
                self.bp1 = zone.bp
            if zone.sp is not None:
                self.sp1 = zone.sp
            if zone.zone_name != "OUT_OF_RANGE":
                self.last_zone = zone.zone_name

            # Arm stop entries (equivalent to strategy.entry(..., stop=BP1) & cancel if close > BP1)
            buy_con = (
                self.bp1 is not None
                and in_entry
                and not in_exit
                and self.params.trade_direction in ("BUY", "BOTH")
                and px < self.bp1
            )
            sell_con = (
                self.sp1 is not None
                and in_entry
                and not in_exit
                and self.params.trade_direction in ("SELL", "BOTH")
                and px > self.sp1
            )
            self.pending_buy_armed = buy_con
            self.pending_sell_armed = sell_con
        else:
            self.pending_buy_armed = False
            self.pending_sell_armed = False

        self._prev_close = px
        return None

    def _build_entry_signal(
        self,
        direction: str,
        trigger_level: Decimal,
        spot_price: Decimal,
        timestamp: datetime,
    ) -> EntrySignal:
        strike = calculate_option_strike(
            spot_price=spot_price,
            strike_spread=self.spec.strike_spread,
            strike_dist=self.params.strike_step,
            direction=direction,
        )
        opt_c_or_p = "C" if direction == "BUY" else "P"
        opt_ce_or_pe = "CE" if direction == "BUY" else "PE"
        tsym = build_zebu_option_symbol(
            instrument=self.spec.symbol,
            expiry_day=self.params.expiry_day,
            expiry_month=self.params.expiry_month,
            expiry_year_2d=self.params.expiry_year_2d,
            option_type=opt_c_or_p,
            strike=strike,
            chart_mode=self.params.chart_mode,
        )
        qty = self.params.lots * self.spec.lot_size
        return EntrySignal(
            direction=direction,
            signal_price=trigger_level,
            spot_price=spot_price,
            instrument=self.spec.symbol,
            exchange_segment=self.spec.exchange_segment,
            option_symbol=tsym,
            option_type=opt_ce_or_pe,
            option_strike=strike,
            order_quantity=qty,
            order_transaction_type="B",  # Exact Pine BX: BUY_CON -> Buy CE, SELL_CON -> Buy PE
            timestamp=timestamp,
            zone_name=self.last_zone,
        )
