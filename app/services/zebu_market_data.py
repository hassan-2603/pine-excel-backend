from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional
from zoneinfo import ZoneInfo

import websockets

from app.config import get_settings
from app.services.zebu_auth import ZebuAuthService

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")

MAX_TOKENS_PER_FRAME = 50
SUBSCRIPTION_FRAME_SPACING_SEC = 0.05
MAX_TOTAL_SUBSCRIBED_TOKENS = 800
HEARTBEAT_INACTIVITY_SEC = 15.0
FRONTEND_BROADCAST_INTERVAL_SEC = 0.15


@dataclass(frozen=True)
class MarketTick:
    exchange: str
    token: str
    symbol: str
    ltp: Decimal
    prev_close: Optional[Decimal]
    exchange_timestamp: datetime
    tick_id: str


@dataclass
class QuoteState:
    exchange: str
    token: str
    symbol: str
    lp: Optional[Decimal] = None
    o: Optional[Decimal] = None
    h: Optional[Decimal] = None
    l: Optional[Decimal] = None
    c: Optional[Decimal] = None
    v: Optional[int] = None
    oi: Optional[int] = None
    poi: Optional[int] = None
    bp1: Optional[Decimal] = None
    sp1: Optional[Decimal] = None
    bq1: Optional[int] = None
    sq1: Optional[int] = None
    ft: Optional[str] = None
    last_tick_mono: float = field(default_factory=time.monotonic)
    updated_at: datetime = field(default_factory=lambda: datetime.now(IST))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "exchange": self.exchange,
            "token": self.token,
            "symbol": self.symbol,
            "lp": str(self.lp) if self.lp is not None else None,
            "o": str(self.o) if self.o is not None else None,
            "h": str(self.h) if self.h is not None else None,
            "l": str(self.l) if self.l is not None else None,
            "c": str(self.c) if self.c is not None else None,
            "v": self.v,
            "oi": self.oi,
            "poi": self.poi,
            "bp1": str(self.bp1) if self.bp1 is not None else None,
            "sp1": str(self.sp1) if self.sp1 is not None else None,
            "bq1": self.bq1,
            "sq1": self.sq1,
            "ft": self.ft,
            "updated_at": self.updated_at.isoformat(),
        }


def _to_dec(val: Any) -> Optional[Decimal]:
    if val is None or val == "":
        return None
    try:
        return Decimal(str(val))
    except InvalidOperation:
        return None


def _to_int(val: Any) -> Optional[int]:
    if val is None or val == "":
        return None
    try:
        return int(float(str(val)))
    except ValueError:
        return None


class QuoteStateCache:
    """
    Stateful delta-merging quote cache for NorenWS (tk, tf, dk, df).
    - Merges partial packets without overwriting missing fields.
    - Protects prev_oi (poi) from being overwritten with 0.
    - Tracks monotonic timestamp for stale-quote detection.
    """

    def __init__(self, stale_seconds: int = 15) -> None:
        self.stale_seconds = stale_seconds
        self._by_key: Dict[str, QuoteState] = {}
        self._by_symbol: Dict[str, QuoteState] = {}
        self._dirty_keys: set[str] = set()

    def merge_packet(self, exchange: str, token: str, symbol: str, packet: Dict[str, Any]) -> QuoteState:
        key = f"{exchange}|{token}"
        st = self._by_key.get(key)
        if st is None:
            st = QuoteState(exchange=exchange, token=token, symbol=symbol)
            self._by_key[key] = st
        elif symbol and st.symbol != symbol:
            st.symbol = symbol

        for fname in ("lp", "o", "h", "l", "c", "bp1", "sp1"):
            val = _to_dec(packet.get(fname))
            if val is not None:
                setattr(st, fname, val)

        for fname in ("v", "oi", "bq1", "sq1"):
            val = _to_int(packet.get(fname))
            if val is not None:
                setattr(st, fname, val)

        # Protect prev_oi (poi) from being overwritten with 0
        poi_val = _to_int(packet.get("poi"))
        if poi_val is not None and poi_val > 0:
            st.poi = poi_val

        if packet.get("ft"):
            st.ft = str(packet["ft"])

        st.last_tick_mono = time.monotonic()
        st.updated_at = datetime.now(IST)
        self._by_symbol[st.symbol.upper()] = st
        self._dirty_keys.add(key)
        return st

    def get(self, key_or_symbol: str) -> Optional[QuoteState]:
        return self._by_key.get(key_or_symbol) or self._by_symbol.get(key_or_symbol.upper())

    def is_stale(self, key_or_symbol: str) -> bool:
        st = self.get(key_or_symbol)
        if st is None:
            return True
        return (time.monotonic() - st.last_tick_mono) > self.stale_seconds

    def pop_dirty_snapshots(self) -> List[Dict[str, Any]]:
        if not self._dirty_keys:
            return []
        keys = list(self._dirty_keys)
        self._dirty_keys.clear()
        return [self._by_key[k].to_dict() for k in keys if k in self._by_key]

    def flush(self) -> None:
        self._by_key.clear()
        self._by_symbol.clear()
        self._dirty_keys.clear()


TickCallback = Callable[[MarketTick], Awaitable[None]]
OrderUpdateCallback = Callable[[Dict[str, Any]], Awaitable[None]]
QuoteBatchCallback = Callable[[List[Dict[str, Any]]], Awaitable[None]]


class ZebuMarketDataService:
    """
    Production NorenWS client (`wss://go.mynt.in/NorenWSTP/`):
    - ping_interval=20, ping_timeout=10, exponential backoff (1s -> 30s)
    - Waits for {"t": "ck", "s": "OK"} before setting ws_connected = True
    - Sends {"t": "h"} heartbeat every 15s of inactivity
    - Chunked subscriptions: max 50 tokens/frame with 50ms spacing, hard cap 800 tokens
    - Stateful QuoteStateCache with delta merging & 150ms throttled frontend broadcast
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

        self.quote_cache = QuoteStateCache(stale_seconds=self.stale_seconds)
        self._running = False
        self._connected = False
        self._task: Optional[asyncio.Task] = None
        self._broadcast_task: Optional[asyncio.Task] = None
        self._ws = None
        self._subscriptions: Dict[str, str] = {}  # "EXCH|TOKEN" -> symbol
        self._last_tick_at: Optional[datetime] = None
        self._last_rx_mono: float = time.monotonic()
        self._last_ticks: Dict[str, MarketTick] = {}
        self._seen_tick_keys: Dict[str, str] = {}

        self._on_tick: Optional[TickCallback] = None
        self._on_order_update: Optional[OrderUpdateCallback] = None
        self._on_quote_batch: Optional[QuoteBatchCallback] = None

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def is_stale(self) -> bool:
        if self._last_tick_at is None:
            return True
        return (datetime.now(IST) - self._last_tick_at).total_seconds() > self.stale_seconds

    @property
    def last_tick_at(self) -> Optional[datetime]:
        return self._last_tick_at

    def get_latest_tick(self, symbol_or_key: str) -> Optional[MarketTick]:
        return self._last_ticks.get(symbol_or_key)

    def set_callbacks(
        self,
        on_tick: Optional[TickCallback] = None,
        on_order_update: Optional[OrderUpdateCallback] = None,
        on_quote_batch: Optional[QuoteBatchCallback] = None,
    ) -> None:
        self._on_tick = on_tick
        self._on_order_update = on_order_update
        self._on_quote_batch = on_quote_batch

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._run_loop(), name="zebu-ws-market-data")
        self._broadcast_task = asyncio.create_task(self._broadcast_loop(), name="zebu-quote-broadcast-150ms")

    async def stop(self) -> None:
        self._running = False
        self._connected = False
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
        for t in (self._task, self._broadcast_task):
            if t is not None:
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass
        self._task = None
        self._broadcast_task = None

    def flush_intraday_cache(self) -> None:
        """Called during daily 08:45 AM IST pre-market reset."""
        self.quote_cache.flush()
        self._last_ticks.clear()
        self._seen_tick_keys.clear()

    async def subscribe(self, exchange: str, token: str, symbol: str, depth: bool = False) -> None:
        await self.subscribe_many([(exchange, token, symbol)], depth=depth)

    async def subscribe_many(self, items: Iterable[tuple[str, str, str]], depth: bool = False) -> None:
        new_keys: List[str] = []
        for exch, tok, sym in items:
            key = f"{exch}|{tok}"
            if key not in self._subscriptions and len(self._subscriptions) >= MAX_TOTAL_SUBSCRIBED_TOKENS:
                logger.warning("Subscription safety cap (%d) reached; skipping %s", MAX_TOTAL_SUBSCRIBED_TOKENS, key)
                continue
            self._subscriptions[key] = sym
            new_keys.append(key)

        if self._connected and self._ws is not None and new_keys:
            await self._send_chunked_frames(self._ws, "d" if depth else "t", new_keys)

    async def unsubscribe_many(self, keys: Iterable[str], depth: bool = False) -> None:
        drop_keys: List[str] = []
        for key in keys:
            if key in self._subscriptions:
                self._subscriptions.pop(key, None)
                drop_keys.append(key)
        if self._connected and self._ws is not None and drop_keys:
            await self._send_chunked_frames(self._ws, "ud" if depth else "u", drop_keys)

    @staticmethod
    async def _send_chunked_frames(ws, msg_type: str, keys: List[str]) -> None:
        for i in range(0, len(keys), MAX_TOKENS_PER_FRAME):
            chunk = keys[i : i + MAX_TOKENS_PER_FRAME]
            await ws.send(json.dumps({"t": msg_type, "k": "#".join(chunk)}))
            if i + MAX_TOKENS_PER_FRAME < len(keys):
                await asyncio.sleep(SUBSCRIPTION_FRAME_SPACING_SEC)

    async def inject_tick(self, tick: MarketTick) -> None:
        if tick.ltp <= 0:
            return
        key = f"{tick.exchange}|{tick.token}"
        if self._seen_tick_keys.get(key) == tick.tick_id:
            return
        self._seen_tick_keys[key] = tick.tick_id
        self._last_tick_at = datetime.now(IST)
        self._last_ticks[key] = tick
        self._last_ticks[tick.symbol] = tick
        self.quote_cache.merge_packet(
            tick.exchange,
            tick.token,
            tick.symbol,
            {"lp": str(tick.ltp), "c": str(tick.prev_close) if tick.prev_close else None},
        )
        if self._on_tick:
            await self._on_tick(tick)

    async def _broadcast_loop(self) -> None:
        while self._running:
            await asyncio.sleep(FRONTEND_BROADCAST_INTERVAL_SEC)
            if self._on_quote_batch:
                batch = self.quote_cache.pop_dirty_snapshots()
                if batch:
                    try:
                        await self._on_quote_batch(batch)
                    except Exception:
                        pass

    async def _heartbeat_loop(self, ws) -> None:
        while self._running and self._connected:
            await asyncio.sleep(5.0)
            if (time.monotonic() - self._last_rx_mono) >= HEARTBEAT_INACTIVITY_SEC:
                try:
                    await ws.send(json.dumps({"t": "h"}))
                    self._last_rx_mono = time.monotonic()
                except Exception:
                    break

    async def _run_loop(self) -> None:
        backoff = 1.0
        while self._running:
            session = self.auth.get_active_session()
            if not session:
                self._connected = False
                await asyncio.sleep(2.0)
                continue

            hb_task: Optional[asyncio.Task] = None
            target_ws_url = "wss://go.mynt.in/NorenWSAPI/" if session.auth_mode == "OAUTH" else self.ws_url
            try:
                async with websockets.connect(target_ws_url, ping_interval=20, ping_timeout=10) as ws:
                    self._ws = ws
                    self._last_rx_mono = time.monotonic()

                    # Send NorenWS connect handshake (OAuth uses t="a" + accesstoken; QuickAuth uses t="c" + susertoken)
                    if session.auth_mode == "OAUTH":
                        handshake = {
                            "t": "a",
                            "uid": session.client_id,
                            "actid": session.actid,
                            "accesstoken": session.susertoken,
                            "source": "API",
                        }
                    else:
                        handshake = {
                            "t": "c",
                            "uid": session.client_id,
                            "actid": session.actid,
                            "source": "API",
                            "susertoken": session.susertoken,
                        }
                    await ws.send(json.dumps(handshake))

                    # Wait explicitly for ack (ck / ak) before marking connected
                    ack_raw = await asyncio.wait_for(ws.recv(), timeout=10.0)
                    ack = json.loads(ack_raw)
                    if ack.get("t") not in ("ck", "ak") or str(ack.get("s", "")).upper() != "OK":
                        raise RuntimeError(f"NorenWS handshake rejected: {ack}")

                    self._connected = True
                    self._last_rx_mono = time.monotonic()
                    backoff = 1.0

                    # Subscribe to live order updates + chunked market tokens
                    await ws.send(json.dumps({"t": "o", "actid": session.actid}))
                    if self._subscriptions:
                        await self._send_chunked_frames(ws, "t", list(self._subscriptions.keys()))

                    hb_task = asyncio.create_task(self._heartbeat_loop(ws), name="zebu-ws-heartbeat")

                    async for raw_msg in ws:
                        self._last_rx_mono = time.monotonic()
                        await self._handle_message(raw_msg)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self._connected = False
                logger.warning("Zebu WebSocket disconnected (%s); reconnecting in %.1fs", exc, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, 30.0)
            finally:
                self._connected = False
                self._ws = None
                if hb_task is not None:
                    hb_task.cancel()
                    try:
                        await hb_task
                    except asyncio.CancelledError:
                        pass

    async def _handle_message(self, raw_msg: str) -> None:
        try:
            msg = json.loads(raw_msg)
        except json.JSONDecodeError:
            return

        msg_type = msg.get("t")
        if msg_type in ("tk", "tf", "dk", "df"):
            exch = msg.get("e", "")
            tk = msg.get("tk", "")
            if not exch or not tk:
                return
            key = f"{exch}|{tk}"
            symbol = self._subscriptions.get(key, msg.get("ts", key))
            state = self.quote_cache.merge_packet(exch, tk, symbol, msg)
            if state.lp is None or state.lp <= 0:
                return

            ft_raw = msg.get("ft")
            if ft_raw and str(ft_raw).isdigit():
                exch_ts = datetime.fromtimestamp(int(ft_raw), tz=IST)
            else:
                exch_ts = datetime.now(IST)

            tick_id = f"{key}|{ft_raw or exch_ts.isoformat()}|{state.lp}"
            if self._seen_tick_keys.get(key) == tick_id:
                return
            self._seen_tick_keys[key] = tick_id
            self._last_tick_at = datetime.now(IST)
            tick = MarketTick(
                exchange=exch,
                token=tk,
                symbol=symbol,
                ltp=state.lp,
                prev_close=state.c,
                exchange_timestamp=exch_ts,
                tick_id=tick_id,
            )
            self._last_ticks[key] = tick
            self._last_ticks[symbol] = tick
            if self._on_tick:
                await self._on_tick(tick)
        elif msg_type == "om" and self._on_order_update:
            await self._on_order_update(msg)
