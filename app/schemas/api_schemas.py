from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any, List, Optional
from pydantic import BaseModel, Field


class BrokerCredentialsInput(BaseModel):
    client_id: str = Field(..., min_length=2, max_length=64)
    password: str = Field(..., min_length=1)
    base_key: str = Field(..., min_length=1)
    totp_secret: str = Field(..., min_length=6)
    vendor_code: str = Field(..., min_length=2, max_length=64)
    imei: str = Field(default="abc1234", max_length=64)
    broker_name: str = Field(default="ZEBU_MAIN", max_length=32)


class CloneSessionRequest(BaseModel):
    source_broker_name: str = "ZEBU_MAIN"
    target_broker_name: str = "ZEBU_PINE"


class OAuthConfigInput(BaseModel):
    oauth_client_id: str = Field(..., min_length=2, max_length=64)  # e.g. Z69661_U
    oauth_secret: str = Field(..., min_length=8)


class OAuthExchangeCodeInput(BaseModel):
    code: str = Field(..., min_length=4)


class BrokerStatusResponse(BaseModel):
    broker_name: str = "ZEBU_MAIN"
    client_id: Optional[str] = None
    user_id_masked: Optional[str] = None
    vendor_code: Optional[str] = None
    masked_base_key: Optional[str] = None
    is_connected: bool = False
    ws_connected: bool = False
    last_login_at: Optional[datetime] = None
    expires_at: Optional[datetime] = None


class GenerateLevelsRequest(BaseModel):
    instrument: str = "NIFTY"
    reference_price: Decimal = Field(..., gt=0)
    negative_reference_price: Optional[Decimal] = Field(default=None, gt=0)
    series_type: str = "INDEX_SMALL"
    reference_price_type: str = "INDEX_PREV_CLOSE"
    trading_date: Optional[date] = None


class StrategyUpdateRequest(BaseModel):
    instrument: Optional[str] = None
    expiry_day: Optional[str] = None
    expiry_month: Optional[str] = None
    expiry_year_2d: Optional[str] = None
    trade_mode: Optional[str] = None
    target_levels_above: Optional[int] = Field(default=None, ge=1, le=20)
    sl_levels_below: Optional[int] = Field(default=None, ge=1, le=20)
    trade_direction: Optional[str] = None
    lots: Optional[int] = Field(default=None, ge=1)
    strike_step: Optional[int] = None
    chart_mode: Optional[str] = None
    excel_series_type: Optional[str] = None
    option_series_type: Optional[str] = None
    level_tracking_mode: Optional[str] = None
    final_target_rule: Optional[str] = None
    entry_start_time: Optional[str] = None
    entry_end_time: Optional[str] = None
    square_off_time: Optional[str] = None
    max_daily_loss: Optional[Decimal] = None
    daily_target: Optional[Decimal] = None
    max_daily_trades: Optional[int] = None
    max_open_positions: Optional[int] = None
    max_position_qty: Optional[int] = None
    trading_mode: Optional[str] = None
    strict_pine_ml_zone: Optional[bool] = None


class ReplayTickInput(BaseModel):
    symbol: str = "NIFTY"
    price: Decimal = Field(..., gt=0)
    timestamp: Optional[datetime] = None


class ReplayBatchRequest(BaseModel):
    ticks: List[ReplayTickInput]
