from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Optional
from zoneinfo import ZoneInfo

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    JSON,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base

IST = ZoneInfo("Asia/Kolkata")


def now_ist() -> datetime:
    return datetime.now(IST)


class BrokerAccount(Base):
    __tablename__ = "broker_accounts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    broker_name: Mapped[str] = mapped_column(String(32), default="ZEBU", nullable=False)
    client_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    vendor_code: Mapped[str] = mapped_column(String(64), nullable=False)
    is_connected: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    last_login_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    session_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_ist, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_ist, onupdate=now_ist, nullable=False)


class EncryptedCredential(Base):
    __tablename__ = "encrypted_credentials"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    broker_account_id: Mapped[int] = mapped_column(ForeignKey("broker_accounts.id", ondelete="CASCADE"), unique=True, nullable=False)
    encrypted_password: Mapped[str] = mapped_column(Text, nullable=False)
    encrypted_base_key: Mapped[str] = mapped_column(Text, nullable=False)
    encrypted_totp_secret: Mapped[str] = mapped_column(Text, nullable=False)
    encrypted_session_token: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_ist, onupdate=now_ist, nullable=False)


class TradingStrategy(Base):
    __tablename__ = "trading_strategies"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    instrument: Mapped[str] = mapped_column(String(32), default="NIFTY", nullable=False)
    expiry_day: Mapped[str] = mapped_column(String(2), default="19", nullable=False)
    expiry_month: Mapped[str] = mapped_column(String(3), default="MAY", nullable=False)
    expiry_year_2d: Mapped[str] = mapped_column(String(2), default="26", nullable=False)
    trade_mode: Mapped[str] = mapped_column(String(32), default="OPTIONS_INTRADAY", nullable=False)  # OPTIONS_INTRADAY, OPTION_SWING, INDEX
    target_levels_above: Mapped[int] = mapped_column(Integer, default=2, nullable=False)
    sl_levels_below: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    trade_direction: Mapped[str] = mapped_column(String(10), default="BUY", nullable=False)  # BUY, SELL, BOTH
    lots: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    strike_step: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    chart_mode: Mapped[str] = mapped_column(String(32), default="INDEX_KA_CHART", nullable=False)
    excel_series_type: Mapped[str] = mapped_column(String(48), default="INDEX_SMALL", nullable=False)
    option_series_type: Mapped[str] = mapped_column(String(48), default="OPTION_PREMIUM_EXTENDED", nullable=False)
    level_tracking_mode: Mapped[str] = mapped_column(String(32), default="UNDERLYING_INDEX", nullable=False)
    final_target_rule: Mapped[str] = mapped_column(String(32), default="EXIT_AT_FINAL_TARGET", nullable=False)
    entry_start_time: Mapped[str] = mapped_column(String(8), default="09:15", nullable=False)
    entry_end_time: Mapped[str] = mapped_column(String(8), default="15:15", nullable=False)
    square_off_time: Mapped[str] = mapped_column(String(8), default="15:15", nullable=False)
    max_daily_loss: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=Decimal("25000"), nullable=False)
    daily_target: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=Decimal("50000"), nullable=False)
    max_daily_trades: Mapped[int] = mapped_column(Integer, default=5, nullable=False)
    max_open_positions: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    max_position_qty: Mapped[int] = mapped_column(Integer, default=1000, nullable=False)
    trading_mode: Mapped[str] = mapped_column(String(16), default="PAPER", nullable=False)  # PAPER | LIVE
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    strict_pine_ml_zone: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    use_manual_reference_price: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    manual_reference_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_ist, onupdate=now_ist, nullable=False)


class ExcelReferencePrice(Base):
    __tablename__ = "excel_reference_prices"
    __table_args__ = (
        UniqueConstraint("instrument", "reference_price_type", "trading_date", name="uq_ref_price_day"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    instrument: Mapped[str] = mapped_column(String(64), nullable=False)
    reference_price_type: Mapped[str] = mapped_column(String(32), nullable=False)
    trading_date: Mapped[date] = mapped_column(Date, nullable=False)
    reference_price_positive: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    reference_price_negative: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    source: Mapped[str] = mapped_column(String(64), default="PREV_CLOSE", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_ist, nullable=False)


class GeneratedLevelSeriesRecord(Base):
    __tablename__ = "generated_level_series"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    reference_price_id: Mapped[int] = mapped_column(ForeignKey("excel_reference_prices.id", ondelete="CASCADE"), nullable=False)
    instrument: Mapped[str] = mapped_column(String(64), nullable=False)
    series_type: Mapped[str] = mapped_column(String(48), nullable=False)
    polarity: Mapped[str] = mapped_column(String(16), nullable=False)  # POSITIVE | NEGATIVE | REFERENCE
    sequence_no: Mapped[int] = mapped_column(Integer, nullable=False)
    percentage: Mapped[Decimal] = mapped_column(Numeric(12, 6), nullable=False)
    calculated_price: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    trading_date: Mapped[date] = mapped_column(Date, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_ist, nullable=False)


class TradingSignalRecord(Base):
    __tablename__ = "trading_signals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    strategy_id: Mapped[Optional[int]] = mapped_column(ForeignKey("trading_strategies.id"), nullable=True)
    instrument: Mapped[str] = mapped_column(String(64), nullable=False)
    option_symbol: Mapped[str] = mapped_column(String(64), nullable=False)
    direction: Mapped[str] = mapped_column(String(10), nullable=False)
    signal_price: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    spot_price: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    zone_name: Mapped[str] = mapped_column(String(48), nullable=False)
    status: Mapped[str] = mapped_column(String(24), default="GENERATED", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_ist, nullable=False)


class OrderRecord(Base):
    __tablename__ = "orders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_order_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    broker_order_id: Mapped[Optional[str]] = mapped_column(String(64), index=True, nullable=True)
    trade_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    exchange: Mapped[str] = mapped_column(String(16), nullable=False)
    tradingsymbol: Mapped[str] = mapped_column(String(64), nullable=False)
    transaction_type: Mapped[str] = mapped_column(String(4), nullable=False)  # B or S
    order_purpose: Mapped[str] = mapped_column(String(24), nullable=False)  # ENTRY, STOP_LOSS, TARGET, SQUARE_OFF, EMERGENCY
    product_type: Mapped[str] = mapped_column(String(8), default="I", nullable=False)
    price_type: Mapped[str] = mapped_column(String(12), default="MKT", nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    filled_quantity: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    price: Mapped[Decimal] = mapped_column(Numeric(18, 6), default=Decimal("0"), nullable=False)
    trigger_price: Mapped[Decimal] = mapped_column(Numeric(18, 6), default=Decimal("0"), nullable=False)
    average_fill_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6), nullable=True)
    status: Mapped[str] = mapped_column(String(24), default="CREATED", nullable=False)
    reject_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    trading_mode: Mapped[str] = mapped_column(String(16), default="PAPER", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_ist, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_ist, onupdate=now_ist, nullable=False)


class ExecutionRecord(Base):
    __tablename__ = "executions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), nullable=False)
    trade_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    broker_fill_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    fill_quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    fill_price: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    charges: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=Decimal("0"), nullable=False)
    executed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_ist, nullable=False)


class ActivePositionRecord(Base):
    __tablename__ = "active_positions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trade_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    strategy_id: Mapped[Optional[int]] = mapped_column(ForeignKey("trading_strategies.id"), nullable=True)
    instrument: Mapped[str] = mapped_column(String(64), nullable=False)
    contract_symbol: Mapped[str] = mapped_column(String(64), nullable=False)
    exchange: Mapped[str] = mapped_column(String(16), nullable=False)
    direction: Mapped[str] = mapped_column(String(10), nullable=False)  # BUY or SELL (signal direction)
    trading_mode: Mapped[str] = mapped_column(String(16), default="PAPER", nullable=False)
    series_type: Mapped[str] = mapped_column(String(48), nullable=False)
    reference_price: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    filled_quantity: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    entry_price: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    current_market_price: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    exit_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6), nullable=True)
    initial_level_index: Mapped[int] = mapped_column(Integer, nullable=False)
    current_level_index: Mapped[int] = mapped_column(Integer, nullable=False)
    stop_loss_index: Mapped[int] = mapped_column(Integer, nullable=False)
    target_index: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    final_target_index: Mapped[int] = mapped_column(Integer, nullable=False)
    current_level_price: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    previous_level_price: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    active_stop_loss: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    next_target: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6), nullable=True)
    final_target: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    final_target_rule: Mapped[str] = mapped_column(String(32), default="EXIT_AT_FINAL_TARGET", nullable=False)
    active_sl_order_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    state: Mapped[str] = mapped_column(String(32), default="ACTIVE", nullable=False)
    transition_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    unrealized_pnl: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=Decimal("0"), nullable=False)
    realized_pnl: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=Decimal("0"), nullable=False)
    charges: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=Decimal("0"), nullable=False)
    exit_reason: Mapped[Optional[str]] = mapped_column(String(48), nullable=True)
    entry_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_ist, nullable=False)
    exit_time: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_ist, onupdate=now_ist, nullable=False)


class TradeStateTransitionRecord(Base):
    __tablename__ = "trade_state_transitions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trade_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    transition_seq: Mapped[int] = mapped_column(Integer, nullable=False)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    trigger_price: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    previous_level_index: Mapped[int] = mapped_column(Integer, nullable=False)
    new_level_index: Mapped[int] = mapped_column(Integer, nullable=False)
    previous_level_price: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    new_level_price: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    old_stop_loss: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    new_stop_loss: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    old_target: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6), nullable=True)
    new_target: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_ist, nullable=False)


class StopLossHistoryRecord(Base):
    __tablename__ = "stop_loss_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trade_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    old_stop_loss: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    new_stop_loss: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    broker_order_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    reason: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_ist, nullable=False)


class TargetHistoryRecord(Base):
    __tablename__ = "target_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trade_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    achieved_level_index: Mapped[int] = mapped_column(Integer, nullable=False)
    achieved_target_price: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    next_target_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 6), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_ist, nullable=False)


class DailyPnLRecord(Base):
    __tablename__ = "daily_pnl"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trading_date: Mapped[date] = mapped_column(Date, unique=True, nullable=False)
    realized_pnl: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=Decimal("0"), nullable=False)
    unrealized_pnl: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=Decimal("0"), nullable=False)
    charges: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=Decimal("0"), nullable=False)
    net_pnl: Mapped[Decimal] = mapped_column(Numeric(18, 4), default=Decimal("0"), nullable=False)
    trade_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_ist, onupdate=now_ist, nullable=False)


class SystemEventRecord(Base):
    __tablename__ = "system_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    severity: Mapped[str] = mapped_column(String(16), default="INFO", nullable=False)
    category: Mapped[str] = mapped_column(String(48), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    details: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_ist, nullable=False)


class AuditLogRecord(Base):
    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    actor: Mapped[str] = mapped_column(String(64), default="SYSTEM", nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(48), nullable=False)
    entity_id: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_ist, nullable=False)
