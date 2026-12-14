from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Optional


@dataclass
class RiskLimits:
    max_daily_loss: Decimal = Decimal("25000")
    daily_target: Decimal = Decimal("50000")
    max_daily_trades: int = 5
    max_open_positions: int = 1
    max_position_qty: int = 1000


@dataclass(frozen=True)
class RiskDecision:
    allowed: bool
    reason: str


class RiskManager:
    """
    Mandatory pre-trade & runtime risk controls:
    - Maximum daily loss
    - Maximum daily trade count
    - Maximum open positions & quantity
    - Duplicate-entry prevention
    - Broker session health & market data freshness checks
    - Automatic suspension on critical errors
    """

    def __init__(self, limits: Optional[RiskLimits] = None) -> None:
        self.limits = limits or RiskLimits()
        self.new_entries_stopped: bool = False
        self.trading_paused: bool = False
        self.suspended_reason: Optional[str] = None
        self._active_entry_keys: set[str] = set()

    def suspend(self, reason: str) -> None:
        self.suspended_reason = reason
        self.new_entries_stopped = True

    def clear_suspension(self) -> None:
        self.suspended_reason = None
        self.new_entries_stopped = False
        self.trading_paused = False

    def mark_entry_in_flight(self, dedup_key: str) -> None:
        self._active_entry_keys.add(dedup_key)

    def release_entry_in_flight(self, dedup_key: str) -> None:
        self._active_entry_keys.discard(dedup_key)

    def check_new_entry(
        self,
        *,
        trading_mode: str,
        live_trading_globally_enabled: bool,
        broker_connected: bool,
        market_data_fresh: bool,
        reconciliation_complete: bool,
        current_daily_pnl: Decimal,
        today_trade_count: int,
        open_position_count: int,
        requested_qty: int,
        spot_price: Decimal,
        dedup_key: str,
    ) -> RiskDecision:
        if self.suspended_reason:
            return RiskDecision(False, f"Trading suspended: {self.suspended_reason}")
        if self.trading_paused:
            return RiskDecision(False, "Trading is paused")
        if self.new_entries_stopped:
            return RiskDecision(False, "New entries are stopped")
        if not reconciliation_complete:
            return RiskDecision(False, "Startup broker reconciliation not completed")
        if spot_price <= 0:
            return RiskDecision(False, f"Invalid market price: {spot_price}")
        if not market_data_fresh:
            return RiskDecision(False, "Market data is stale or disconnected")
        if trading_mode == "LIVE":
            if not live_trading_globally_enabled:
                return RiskDecision(False, "Live trading is disabled by server configuration")
            if not broker_connected:
                return RiskDecision(False, "Zebu broker session is disconnected")
        if dedup_key in self._active_entry_keys:
            return RiskDecision(False, f"Duplicate entry prevented for {dedup_key}")
        if open_position_count >= self.limits.max_open_positions:
            return RiskDecision(
                False,
                f"Max open positions reached ({open_position_count}/{self.limits.max_open_positions})",
            )
        if today_trade_count >= self.limits.max_daily_trades:
            return RiskDecision(
                False,
                f"Max daily trades reached ({today_trade_count}/{self.limits.max_daily_trades})",
            )
        if requested_qty <= 0 or requested_qty > self.limits.max_position_qty:
            return RiskDecision(
                False,
                f"Requested quantity {requested_qty} exceeds max_position_qty ({self.limits.max_position_qty})",
            )
        if current_daily_pnl <= -abs(self.limits.max_daily_loss):
            self.suspend(f"Max daily loss limit breached ({current_daily_pnl})")
            return RiskDecision(False, self.suspended_reason)
        if self.limits.daily_target > 0 and current_daily_pnl >= self.limits.daily_target:
            return RiskDecision(False, f"Daily target reached ({current_daily_pnl} >= {self.limits.daily_target})")

        return RiskDecision(True, "OK")
