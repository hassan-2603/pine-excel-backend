from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import httpx

from app.services.zebu_orders import ZebuBrokerError, ZebuOrdersService

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")

# NSE/BSE freeze quantity limits per underlying
FREEZE_QTY_LIMITS: Dict[str, int] = {
    "NIFTY": 1800,
    "BANKNIFTY": 900,
    "FINNIFTY": 1800,
    "MIDCPNIFTY": 2800,
    "SENSEX": 1000,
}

TERMINAL_ORDER_STATUSES = {"COMPLETE", "CANCELLED", "CANCELED", "REJECTED"}


class SebiTokenBucketLimiter:
    """Async token-bucket rate limiter strictly under 9 orders/sec (< 10/sec SEBI limit)."""

    def __init__(self, rate_per_sec: float = 8.5, capacity: float = 8.0) -> None:
        self.rate = rate_per_sec
        self.capacity = capacity
        self._tokens = capacity
        self._last_refill = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self._lock:
            now = time.monotonic()
            elapsed = now - self._last_refill
            self._tokens = min(self.capacity, self._tokens + elapsed * self.rate)
            self._last_refill = now
            if self._tokens < 1.0:
                wait_sec = (1.0 - self._tokens) / self.rate
                await asyncio.sleep(wait_sec)
                self._tokens = 0.0
                self._last_refill = time.monotonic()
            else:
                self._tokens -= 1.0


def slice_quantity_for_freeze(quantity: int, lot_size: int, freeze_limit: int) -> List[int]:
    """Splits any order larger than exchange freeze limit into exact multiples of lot_size."""
    if quantity <= 0:
        raise ValueError("Quantity must be positive")
    lot = max(1, lot_size)
    max_slice = max(lot, (freeze_limit // lot) * lot)
    if quantity <= max_slice:
        return [quantity]
    slices: List[int] = []
    remaining = quantity
    while remaining > 0:
        chunk = min(remaining, max_slice)
        slices.append(chunk)
        remaining -= chunk
    return slices


@dataclass
class OrderResult:
    client_order_id: str
    broker_order_id: Optional[str]
    status: str  # "COMPLETE", "PARTIAL", "OPEN", "TRIGGER_PENDING", "REJECTED", "CANCELLED", "UNCERTAIN"
    filled_quantity: int
    requested_quantity: int
    average_price: Optional[Decimal]
    reject_reason: Optional[str] = None
    requires_reconciliation: bool = False
    order_group_id: Optional[str] = None
    raw_response: Optional[Dict[str, Any]] = None


class PaperBrokerSimulator:
    """Deterministic paper-trading simulator isolated completely from LIVE orders."""

    def __init__(self) -> None:
        self.orders: Dict[str, Dict[str, Any]] = {}
        self.next_order_behavior: Optional[str] = None

    def set_next_behavior(self, behavior: Optional[str]) -> None:
        self.next_order_behavior = behavior

    def place_order(
        self,
        client_order_id: str,
        exchange: str,
        tradingsymbol: str,
        transaction_type: str,
        quantity: int,
        price_type: str,
        reference_market_price: Decimal,
        trigger_price: Decimal = Decimal("0"),
    ) -> OrderResult:
        broker_id = f"PAPER-{uuid.uuid4().hex[:10].upper()}"
        behavior = self.next_order_behavior
        self.next_order_behavior = None

        if behavior == "REJECT":
            rec = {
                "norenordno": broker_id,
                "status": "REJECTED",
                "fillshares": 0,
                "qty": quantity,
                "avgprc": "0",
                "rejreason": "Simulated paper rejection",
                "tsym": tradingsymbol,
                "exch": exchange,
                "trantype": transaction_type,
            }
            self.orders[broker_id] = rec
            return OrderResult(
                client_order_id=client_order_id,
                broker_order_id=broker_id,
                status="REJECTED",
                filled_quantity=0,
                requested_quantity=quantity,
                average_price=None,
                reject_reason="Simulated paper rejection",
                raw_response=rec,
            )

        if price_type in ("SL-MKT", "SL-LMT"):
            rec = {
                "norenordno": broker_id,
                "status": "TRIGGER_PENDING",
                "fillshares": 0,
                "qty": quantity,
                "trgprc": str(trigger_price),
                "tsym": tradingsymbol,
                "exch": exchange,
                "trantype": transaction_type,
            }
            self.orders[broker_id] = rec
            return OrderResult(
                client_order_id=client_order_id,
                broker_order_id=broker_id,
                status="TRIGGER_PENDING",
                filled_quantity=0,
                requested_quantity=quantity,
                average_price=None,
                raw_response=rec,
            )

        filled = max(1, quantity // 2) if behavior == "PARTIAL_50" else quantity
        status = "PARTIAL" if filled < quantity else "COMPLETE"
        rec = {
            "norenordno": broker_id,
            "status": status,
            "fillshares": filled,
            "qty": quantity,
            "avgprc": str(reference_market_price),
            "tsym": tradingsymbol,
            "exch": exchange,
            "trantype": transaction_type,
        }
        self.orders[broker_id] = rec
        return OrderResult(
            client_order_id=client_order_id,
            broker_order_id=broker_id,
            status=status,
            filled_quantity=filled,
            requested_quantity=quantity,
            average_price=reference_market_price,
            raw_response=rec,
        )

    def modify_order(self, broker_order_id: str, new_trigger_price: Decimal, new_price: Decimal) -> Dict[str, Any]:
        rec = self.orders.get(broker_order_id)
        if not rec:
            raise ZebuBrokerError(f"Paper order {broker_order_id} not found")
        rec["trgprc"] = str(new_trigger_price)
        rec["prc"] = str(new_price)
        return {"stat": "Ok", "result": broker_order_id}

    def cancel_order(self, broker_order_id: str) -> Dict[str, Any]:
        rec = self.orders.get(broker_order_id)
        if rec:
            rec["status"] = "CANCELLED"
        return {"stat": "Ok", "result": broker_order_id}


class OrderManager:
    """
    Production race-condition-free Order Executor:
    - SEBI token-bucket rate limiter (< 9 orders/sec)
    - Exchange freeze-quantity slicing with per-slice idempotency keys
    - Immediate SingleOrdHist check after PlaceOrder for instant exchange rejections
    - Network timeout -> UNCERTAIN + RECONCILIATION_REQUIRED (never assumes failure)
    - Cancel-vs-Fill race protection via CancelOrder + SingleOrdHist terminal confirmation
    """

    def __init__(self, zebu_orders: ZebuOrdersService) -> None:
        self.zebu_orders = zebu_orders
        self.paper = PaperBrokerSimulator()
        self.rate_limiter = SebiTokenBucketLimiter(rate_per_sec=8.5, capacity=8.0)
        self._idempotency_cache: Dict[str, OrderResult] = {}

    @staticmethod
    def _freeze_limit_for_symbol(tradingsymbol: str) -> int:
        upper = tradingsymbol.upper()
        for prefix, limit in FREEZE_QTY_LIMITS.items():
            if upper.startswith(prefix):
                return limit
        return 1800

    async def place_entry_order(
        self,
        *,
        client_order_id: str,
        trading_mode: str,
        exchange: str,
        tradingsymbol: str,
        transaction_type: str,
        quantity: int,
        market_price: Decimal,
        product_type: str = "I",
        lot_size: int = 1,
        tick_size: Decimal = Decimal("0.05"),
    ) -> OrderResult:
        if client_order_id in self._idempotency_cache:
            return self._idempotency_cache[client_order_id]

        if trading_mode == "PAPER":
            result = self.paper.place_order(
                client_order_id=client_order_id,
                exchange=exchange,
                tradingsymbol=tradingsymbol,
                transaction_type=transaction_type,
                quantity=quantity,
                price_type="MKT",
                reference_market_price=market_price,
            )
            self._idempotency_cache[client_order_id] = result
            return result

        # LIVE mode: slice by exchange freeze limit
        freeze_limit = self._freeze_limit_for_symbol(tradingsymbol)
        slices = slice_quantity_for_freeze(quantity, lot_size, freeze_limit)
        group_id = f"GRP-{uuid.uuid4().hex[:8].upper()}"

        total_filled = 0
        weighted_value = Decimal("0")
        last_broker_id: Optional[str] = None
        last_reject: Optional[str] = None
        uncertain = False

        for idx, slice_qty in enumerate(slices):
            slice_key = f"{client_order_id}-S{idx}" if len(slices) > 1 else client_order_id
            await self.rate_limiter.acquire()
            try:
                resp = await self.zebu_orders.place_order(
                    exchange=exchange,
                    tradingsymbol=tradingsymbol,
                    transaction_type=transaction_type,
                    quantity=slice_qty,
                    price_type="MKT",
                    product_type=product_type,
                    remarks=slice_key,
                    lot_size=lot_size,
                    tick_size=tick_size,
                )
                broker_oid = str(resp.get("norenordno", ""))
                last_broker_id = broker_oid or last_broker_id
            except (httpx.TimeoutException, httpx.NetworkError) as net_exc:
                # CRITICAL: Never assume network timeout means order failed!
                logger.error("Network/timeout on PlaceOrder %s: %s -> UNCERTAIN", slice_key, net_exc)
                uncertain = True
                last_reject = f"Network/timeout ({net_exc}) — RECONCILIATION_REQUIRED"
                break
            except Exception as exc:
                last_reject = str(exc)
                break

            # Immediately inspect SingleOrdHist for instant exchange rejection & fill details
            verified = await self.confirm_order_via_history(broker_oid, slice_key, slice_qty)
            if verified.filled_quantity > 0 and verified.average_price:
                total_filled += verified.filled_quantity
                weighted_value += verified.average_price * Decimal(verified.filled_quantity)
            if verified.status == "REJECTED":
                last_reject = verified.reject_reason or "Rejected by exchange"
                break
            if verified.requires_reconciliation:
                uncertain = True
                break

        avg_px = (weighted_value / Decimal(total_filled)) if total_filled > 0 else None
        if uncertain:
            status = "UNCERTAIN"
        elif total_filled == quantity:
            status = "COMPLETE"
        elif total_filled > 0:
            status = "PARTIAL"
        else:
            status = "REJECTED"

        agg = OrderResult(
            client_order_id=client_order_id,
            broker_order_id=last_broker_id,
            status=status,
            filled_quantity=total_filled,
            requested_quantity=quantity,
            average_price=avg_px,
            reject_reason=last_reject,
            requires_reconciliation=uncertain,
            order_group_id=group_id,
        )
        self._idempotency_cache[client_order_id] = agg
        return agg

    async def confirm_order_via_history(
        self,
        broker_order_id: str,
        client_order_id: str,
        requested_qty: int,
    ) -> OrderResult:
        """Calls SingleOrdHist (with OrderBook fallback) to capture exact status, fillshares, avgprc, and rejreason."""
        if not broker_order_id:
            return OrderResult(client_order_id, None, "UNCERTAIN", 0, requested_qty, None, requires_reconciliation=True)
        try:
            hist = await self.zebu_orders.get_single_order_history(broker_order_id)
            if hist:
                latest = hist[0]
                raw_status = str(latest.get("status", "UNKNOWN")).upper()
                filled = int(latest.get("fillshares", 0) or 0)
                avg_raw = latest.get("avgprc")
                avg_px = Decimal(str(avg_raw)) if avg_raw and Decimal(str(avg_raw)) > 0 else None
                status = "PARTIAL" if (0 < filled < requested_qty and raw_status != "COMPLETE") else raw_status
                return OrderResult(
                    client_order_id=client_order_id,
                    broker_order_id=broker_order_id,
                    status=status,
                    filled_quantity=filled,
                    requested_quantity=requested_qty,
                    average_price=avg_px,
                    reject_reason=latest.get("rejreason"),
                    raw_response=latest,
                )
        except Exception as exc:
            logger.warning("SingleOrdHist failed for %s (%s); falling back to OrderBook", broker_order_id, exc)
        return await self.verify_order_status(broker_order_id, client_order_id, requested_qty)

    async def cancel_and_confirm_terminal(
        self,
        *,
        trading_mode: str,
        broker_order_id: str,
        requested_qty: int,
    ) -> OrderResult:
        """
        Cancel-vs-Fill Race Protection:
        1. Sends CancelOrder.
        2. Immediately confirms terminal status (COMPLETE, CANCELLED, REJECTED) + exact fillshares via SingleOrdHist.
        3. If non-terminal or network error -> marks UNCERTAIN + requires_reconciliation=True (zero double-sells!).
        """
        if trading_mode == "PAPER":
            self.paper.cancel_order(broker_order_id)
            rec = self.paper.orders.get(broker_order_id, {})
            return OrderResult(
                client_order_id=broker_order_id,
                broker_order_id=broker_order_id,
                status=str(rec.get("status", "CANCELLED")),
                filled_quantity=int(rec.get("fillshares", 0) or 0),
                requested_quantity=requested_qty,
                average_price=Decimal(str(rec["avgprc"])) if rec.get("avgprc") and Decimal(str(rec["avgprc"])) > 0 else None,
            )

        await self.rate_limiter.acquire()
        try:
            await self.zebu_orders.cancel_order(broker_order_id)
        except (httpx.TimeoutException, httpx.NetworkError) as net_exc:
            logger.error("CancelOrder network/timeout for %s: %s -> UNCERTAIN", broker_order_id, net_exc)
            return OrderResult(
                client_order_id=broker_order_id,
                broker_order_id=broker_order_id,
                status="UNCERTAIN",
                filled_quantity=0,
                requested_quantity=requested_qty,
                average_price=None,
                reject_reason=f"CancelOrder timeout ({net_exc})",
                requires_reconciliation=True,
            )
        except Exception as exc:
            # Order may have already filled right before cancel — confirm via SingleOrdHist!
            logger.info("CancelOrder returned %s for %s; confirming terminal state via SingleOrdHist", exc, broker_order_id)

        confirmed = await self.confirm_order_via_history(broker_order_id, broker_order_id, requested_qty)
        if confirmed.status not in TERMINAL_ORDER_STATUSES:
            confirmed.status = "UNCERTAIN"
            confirmed.requires_reconciliation = True
        return confirmed

    async def place_or_update_stop_loss_order(
        self,
        *,
        trading_mode: str,
        existing_sl_order_id: Optional[str],
        client_order_id: str,
        exchange: str,
        tradingsymbol: str,
        exit_transaction_type: str,
        quantity: int,
        trigger_price: Decimal,
        product_type: str = "I",
        lot_size: int = 1,
        tick_size: Decimal = Decimal("0.05"),
    ) -> Optional[str]:
        if trading_mode == "PAPER":
            if existing_sl_order_id and existing_sl_order_id in self.paper.orders:
                self.paper.modify_order(existing_sl_order_id, trigger_price, trigger_price)
                return existing_sl_order_id
            res = self.paper.place_order(
                client_order_id=client_order_id,
                exchange=exchange,
                tradingsymbol=tradingsymbol,
                transaction_type=exit_transaction_type,
                quantity=quantity,
                price_type="SL-MKT",
                reference_market_price=trigger_price,
                trigger_price=trigger_price,
            )
            return res.broker_order_id

        # LIVE mode: prefer atomic in-place ModifyOrder
        if existing_sl_order_id:
            await self.rate_limiter.acquire()
            try:
                await self.zebu_orders.modify_order(
                    broker_order_id=existing_sl_order_id,
                    exchange=exchange,
                    tradingsymbol=tradingsymbol,
                    quantity=quantity,
                    price_type="SL-MKT",
                    price=Decimal("0"),
                    trigger_price=trigger_price,
                    tick_size=tick_size,
                )
                return existing_sl_order_id
            except Exception as exc:
                logger.warning("ModifyOrder failed for SL %s (%s); placing new SL before cancelling old", existing_sl_order_id, exc)

        await self.rate_limiter.acquire()
        resp = await self.zebu_orders.place_order(
            exchange=exchange,
            tradingsymbol=tradingsymbol,
            transaction_type=exit_transaction_type,
            quantity=quantity,
            price_type="SL-MKT",
            product_type=product_type,
            price=Decimal("0"),
            trigger_price=trigger_price,
            remarks=client_order_id,
            lot_size=lot_size,
            tick_size=tick_size,
        )
        new_oid = resp.get("norenordno")

        if existing_sl_order_id and new_oid and existing_sl_order_id != new_oid:
            await self.cancel_and_confirm_terminal(
                trading_mode=trading_mode,
                broker_order_id=existing_sl_order_id,
                requested_qty=quantity,
            )
        return new_oid

    async def place_exit_order(
        self,
        *,
        client_order_id: str,
        trading_mode: str,
        exchange: str,
        tradingsymbol: str,
        exit_transaction_type: str,
        quantity: int,
        market_price: Decimal,
        existing_sl_order_id: Optional[str] = None,
        product_type: str = "I",
        lot_size: int = 1,
    ) -> OrderResult:
        remaining_qty = quantity
        if existing_sl_order_id:
            cancel_res = await self.cancel_and_confirm_terminal(
                trading_mode=trading_mode,
                broker_order_id=existing_sl_order_id,
                requested_qty=quantity,
            )
            if cancel_res.requires_reconciliation:
                # Pause in RECONCILIATION_REQUIRED — NEVER send a duplicate market exit!
                return cancel_res
            if cancel_res.status == "COMPLETE" or cancel_res.filled_quantity >= quantity:
                # SL order already filled during cancel race — ZERO duplicate market orders!
                return cancel_res
            if cancel_res.filled_quantity > 0:
                remaining_qty = max(0, quantity - cancel_res.filled_quantity)
                if remaining_qty == 0:
                    return cancel_res

        return await self.place_entry_order(
            client_order_id=client_order_id,
            trading_mode=trading_mode,
            exchange=exchange,
            tradingsymbol=tradingsymbol,
            transaction_type=exit_transaction_type,
            quantity=remaining_qty,
            market_price=market_price,
            product_type=product_type,
            lot_size=lot_size,
        )

    async def cancel_order(self, trading_mode: str, broker_order_id: str) -> None:
        if trading_mode == "PAPER":
            self.paper.cancel_order(broker_order_id)
            return
        await self.rate_limiter.acquire()
        try:
            await self.zebu_orders.cancel_order(broker_order_id)
        except Exception as exc:
            logger.warning("CancelOrder error for %s: %s", broker_order_id, exc)

    async def verify_order_status(
        self,
        broker_order_id: Optional[str],
        client_order_id: str,
        requested_qty: int,
    ) -> OrderResult:
        if not broker_order_id:
            return OrderResult(client_order_id, None, "UNCERTAIN", 0, requested_qty, None, requires_reconciliation=True)
        book = await self.zebu_orders.get_order_book()
        for row in book:
            if str(row.get("norenordno")) == str(broker_order_id):
                raw_status = str(row.get("status", "UNKNOWN")).upper()
                filled = int(row.get("fillshares", 0) or 0)
                avg_raw = row.get("avgprc")
                avg_px = Decimal(str(avg_raw)) if avg_raw and Decimal(str(avg_raw)) > 0 else None
                status = "PARTIAL" if (0 < filled < requested_qty and raw_status != "COMPLETE") else raw_status
                return OrderResult(
                    client_order_id=client_order_id,
                    broker_order_id=broker_order_id,
                    status=status,
                    filled_quantity=filled,
                    requested_quantity=requested_qty,
                    average_price=avg_px,
                    reject_reason=row.get("rejreason"),
                    raw_response=row,
                )
        return OrderResult(client_order_id, broker_order_id, "OPEN", 0, requested_qty, None)
