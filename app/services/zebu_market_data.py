from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Awaitable, Callable, Dict, Optional, Set
from zoneinfo import ZoneInfo

import websockets

from app.config import get_settings
from app.services.zebu_auth import ZebuAuthService

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")


@dataclass(frozen=True)
class MarketTick:
    exchange: str
    token: str
    symbol: str
    ltp: Decimal
    prev_close: Optional[Decimal]
    exchange_timestamp: datetime
    tick_id: str


TickCallback = Callable[[MarketTick], Awaitable[None]]
OrderUpdateCallback = Callable[[Dict], Awaitable[None]]


class ZebuMarketDataService:
    """
    Zebu MYNT / NorenOMS WebSocket market-data & order-update client.
    - Maintains live subscriptions (`EXCH|TOKEN`).
    - Auto-reconnects with exponential backoff.
    - Validates every incoming tick and prevents duplicate processing.
    - Detects stale market data (`is_stale`).
    """

    def __init__(
        self,
        auth: ZebuAuthService,
        ws_url: Optional[str] = None,
        stale_seconds: Optional[int] = None,
    ) -> None:
        settings = get_settings()
        self.auth = auth
        self.ws_url = ws_url or settings.zebu_ws_url
        self.stale_seconds = stale_seconds or settings.market_data_stale_seconds

        self._running = False
        self._connected = False
        self._task: Optional[asyncio.Task] = None
        self._ws = None
        self._subscriptions: Dict[str, str] = {}  # "EXCH|TOKEN" -> symbol label
        self._last_tick_at: Optional[datetime] = None
        self._last_ticks: Dict[str, MarketTick] = {}
        self._seen_tick_keys: Dict[str, str] = {}

        self._on_tick: Optional[TickCallback] = None
        self._on_order_update: Optional[OrderUpdateCallback] = None

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def is_stale(self) -> bool:
        if self._last_tick_at is None:
            return True
        delta = (datetime.now(IST) - self._last_tick_at).total_seconds()
        return delta > self.stale_seconds

    @property
    def last_tick_at(self) -> Optional[datetime]:
        return self._last_tick_at

    def get_latest_tick(self, symbol_or_key: str) -> Optional[MarketTick]:
        return self._last_ticks.get(symbol_or_key)

    def set_callbacks(
        self,
        on_tick: Optional[TickCallback] = None,
        on_order_update: Optional[OrderUpdateCallback] = None,
    ) -> None:
        self._on_tick = on_tick
        self._on_order_update = on_order_update

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._run_loop(), name="zebu-ws-market-data")

    async def stop(self) -> None:
        self._running = False
        self._connected = False
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def subscribe(self, exchange: str, token: str, symbol: str) -> None:
        key = f"{exchange}|{token}"
        self._subscriptions[key] = symbol
        if self._connected and self._ws is not None:
            await self._ws.send(json.dumps({"t": "t", "k": key}))

    async def unsubscribe(self, exchange: str, token: str) -> None:
        key = f"{exchange}|{token}"
        self._subscriptions.pop(key, None)
        if self._connected and self._ws is not None:
            await self._ws.send(json.dumps({"t": "u", "k": key}))

    async def inject_tick(self, tick: MarketTick) -> None:
        """
        Accepts a validated tick (used by live WS handler as well as replay/paper testing).
        Enforces positive price validation and duplicate filtering.
        """
        if tick.ltp <= 0:
            return
        key = f"{tick.exchange}|{tick.token}"
        if self._seen_tick_keys.get(key) == tick.tick_id:
            return
        self._seen_tick_keys[key] = tick.tick_id
        self._last_tick_at = datetime.now(IST)
        self._last_ticks[key] = tick
        self._last_ticks[tick.symbol] = tick
        if self._on_tick:
            await self._on_tick(tick)

    async def _run_loop(self) -> None:
        backoff = 1.0
        while self._running:
            if not self.auth.is_connected or not self.auth.session:
                self._connected = False
                await asyncio.sleep(2.0)
                continue

            try:
                async with websockets.connect(self.ws_url, ping_interval=20, ping_timeout=10) as ws:
                    self._ws = ws
                    session = self.auth.session
                    # NorenWS handshake
                    await ws.send(
                        json.dumps(
                            {
                                "t": "c",
                                "uid": session.client_id,
                                "actid": session.client_id,
                                "source": "API",
                                "susertoken": session.susertoken,
                            }
                        )
                    )
                    # Subscribe to order updates
                    await ws.send(json.dumps({"t": "o", "actid": session.client_id}))

                    self._connected = True
                    backoff = 1.0

                    # Re-subscribe active instruments
                    if self._subscriptions:
                        keys = "#".join(self._subscriptions.keys())
                        await ws.send(json.dumps({"t": "t", "k": keys}))

                    async for raw_msg in ws:
                        await self._handle_message(raw_msg)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self._connected = False
                logger.warning("Zebu WebSocket disconnected (%s); reconnecting in %.1fs", type(exc).__name__, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, 30.0)
            finally:
                self._connected = False
                self._ws = None

    async def _handle_message(self, raw_msg: str) -> None:
        try:
            msg = json.loads(raw_msg)
        except json.JSONDecodeError:
            return

        msg_type = msg.get("t")
        if msg_type in ("tk", "tf"):  # Touchline acknowledgement / feed
            exch = msg.get("e", "")
            tk = msg.get("tk", "")
            lp_raw = msg.get("lp")
            if not exch or not tk or lp_raw is None:
                return
            try:
                ltp = Decimal(str(lp_raw))
                prev_c = Decimal(str(msg["c"])) if msg.get("c") else None
            except InvalidOperation:
                return
            if ltp <= 0:
                return

            ft_raw = msg.get("ft")
            if ft_raw and str(ft_raw).isdigit():
                exch_ts = datetime.fromtimestamp(int(ft_raw), tz=IST)
            else:
                exch_ts = datetime.now(IST)

            key = f"{exch}|{tk}"
            symbol = self._subscriptions.get(key, msg.get("ts", key))
            tick_id = f"{key}|{ft_raw or exch_ts.isoformat()}|{ltp}"
            await self.inject_tick(
                MarketTick(
                    exchange=exch,
                    token=tk,
                    symbol=symbol,
                    ltp=ltp,
                    prev_close=prev_c,
                    exchange_timestamp=exch_ts,
                    tick_id=tick_id,
                )
            )
        elif msg_type == "om" and self._on_order_update:  # Order update message
            await self._on_order_update(msg)
