from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from app.services.zebu_orders import ZebuBrokerError, ZebuOrdersService

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")


@dataclass
class OrderResult:
    client_order_id: str
    broker_order_id: Optional[str]
    status: str  # "COMPLETE", "PARTIAL", "OPEN", "TRIGGER_PENDING", "REJECTED", "CANCELLED", "UNKNOWN"
    filled_quantity: int
    requested_quantity: int
    average_price: Optional[Decimal]
    reject_reason: Optional[str] = None
    raw_response: Optional[Dict[str, Any]] = None


class PaperBrokerSimulator:
    """
    Deterministic paper-trading execution simulator supporting full fills,
    configurable partial fills, rejections, and protective SL order lifecycle.
    """

    def __init__(self) -> None:
        self.orders: Dict[str, Dict[str, Any]] = {}
        self.next_order_behavior: Optional[str] = None  # None, "REJECT", "PARTIAL_50"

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
    Broker-aware order execution manager with idempotency, verification against
    broker orderbook (never assuming fills), and safe SL order replacement.
    """

    def __init__(self, zebu_orders: ZebuOrdersService) -> None:
        self.zebu_orders = zebu_orders
        self.paper = PaperBrokerSimulator()
        self._idempotency_cache: Dict[str, OrderResult] = {}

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

        # LIVE mode via Zebu MYNT/NorenOMS
        try:
            resp = await self.zebu_orders.place_order(
                exchange=exchange,
                tradingsymbol=tradingsymbol,
                transaction_type=transaction_type,
                quantity=quantity,
                price_type="MKT",
                product_type=product_type,
                remarks=client_order_id,
            )
            broker_oid = resp.get("norenordno")
        except Exception as exc:
            # Never assume failed API call means order was not placed -> reconcile orderbook!
            logger.error("PlaceOrder exception for %s: %s. Reconciling orderbook.", client_order_id, exc)
            reconciled = await self._find_order_by_remarks(client_order_id)
            if reconciled:
                self._idempotency_cache[client_order_id] = reconciled
                return reconciled
            result = OrderResult(
                client_order_id=client_order_id,
                broker_order_id=None,
                status="REJECTED",
                filled_quantity=0,
                requested_quantity=quantity,
                average_price=None,
                reject_reason=str(exc),
            )
            self._idempotency_cache[client_order_id] = result
            return result

        # Verify actual broker fill from OrderBook (never assume fill on acceptance)
        verified = await self.verify_order_status(broker_oid, client_order_id, quantity)
        self._idempotency_cache[client_order_id] = verified
        return verified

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
    ) -> Optional[str]:
        """
        Safely updates active protective SL order without leaving position unprotected:
        1. If an existing SL order exists, prefer atomic in-place ModifyOrder.
        2. If ModifyOrder fails, place the NEW SL order FIRST, then cancel the OLD SL order.
        """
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

        # LIVE mode
        if existing_sl_order_id:
            try:
                await self.zebu_orders.modify_order(
                    broker_order_id=existing_sl_order_id,
                    exchange=exchange,
                    tradingsymbol=tradingsymbol,
                    quantity=quantity,
                    price_type="SL-MKT",
                    price=Decimal("0"),
                    trigger_price=trigger_price,
                )
                return existing_sl_order_id
            except Exception as exc:
                logger.warning("ModifyOrder failed for SL %s (%s); using place-new-then-cancel-old", existing_sl_order_id, exc)

        # Place new protective SL order BEFORE cancelling old one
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
        )
        new_oid = resp.get("norenordno")

        if existing_sl_order_id and new_oid and existing_sl_order_id != new_oid:
            try:
                await self.zebu_orders.cancel_order(existing_sl_order_id)
            except Exception as exc:
                logger.warning("Failed to cancel replaced SL order %s: %s", existing_sl_order_id, exc)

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
    ) -> OrderResult:
        # Cancel pending SL order first to avoid double-exit
        if existing_sl_order_id:
            await self.cancel_order(trading_mode, existing_sl_order_id)

        return await self.place_entry_order(
            client_order_id=client_order_id,
            trading_mode=trading_mode,
            exchange=exchange,
            tradingsymbol=tradingsymbol,
            transaction_type=exit_transaction_type,
            quantity=quantity,
            market_price=market_price,
            product_type=product_type,
        )

    async def cancel_order(self, trading_mode: str, broker_order_id: str) -> None:
        if trading_mode == "PAPER":
            self.paper.cancel_order(broker_order_id)
            return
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
            return OrderResult(client_order_id, None, "UNKNOWN", 0, requested_qty, None)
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

    async def _find_order_by_remarks(self, client_order_id: str) -> Optional[OrderResult]:
        try:
            book = await self.zebu_orders.get_order_book()
        except Exception:
            return None
        for row in book:
            if row.get("remarks") == client_order_id:
                qty = int(row.get("qty", 0) or 0)
                filled = int(row.get("fillshares", 0) or 0)
                avg_raw = row.get("avgprc")
                avg_px = Decimal(str(avg_raw)) if avg_raw and Decimal(str(avg_raw)) > 0 else None
                return OrderResult(
                    client_order_id=client_order_id,
                    broker_order_id=str(row.get("norenordno")),
                    status=str(row.get("status", "UNKNOWN")).upper(),
                    filled_quantity=filled,
                    requested_quantity=qty,
                    average_price=avg_px,
                    reject_reason=row.get("rejreason"),
                    raw_response=row,
                )
        return None
