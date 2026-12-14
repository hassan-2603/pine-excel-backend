from __future__ import annotations

import logging
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional

from app.services.zebu_auth import ZebuAuthService

logger = logging.getLogger(__name__)


class ZebuBrokerError(Exception):
    pass


def round_to_tick(price: Decimal, tick_size: Decimal = Decimal("0.05")) -> Decimal:
    if price <= 0:
        return Decimal("0")
    steps = (price / tick_size).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return (steps * tick_size).quantize(tick_size)


class ZebuOrdersService:
    """
    Production Zebu MYNT / NorenOMS REST order & account client:
    - Validates qty > 0 and qty % lot_size == 0
    - Rounds prices to tick_size (0.05) or "0" for MKT
    - Implements PlaceOrder, ModifyOrder, CancelOrder, SingleOrdHist, OrderBook, TradeBook, PositionBook, Limits, SearchScrip, GetQuotes
    """

    def __init__(self, auth: ZebuAuthService) -> None:
        self.auth = auth

    def _require_session(self) -> tuple[str, str]:
        session = self.auth.get_active_session()
        if not session:
            raise ZebuBrokerError("Zebu broker session is not connected or expired")
        return session.client_id, session.actid

    async def place_order(
        self,
        exchange: str,
        tradingsymbol: str,
        transaction_type: str,  # "B" or "S"
        quantity: int,
        price_type: str = "MKT",  # "MKT", "LMT", "SL-LMT", "SL-MKT"
        product_type: str = "I",  # "I"=MIS, "M"=NRML, "C"=CNC
        price: Decimal = Decimal("0"),
        trigger_price: Decimal = Decimal("0"),
        retention: str = "DAY",
        remarks: str = "",
        lot_size: int = 1,
        tick_size: Decimal = Decimal("0.05"),
    ) -> Dict[str, Any]:
        uid, actid = self._require_session()
        if quantity <= 0:
            raise ZebuBrokerError(f"Invalid order quantity: {quantity}")
        if lot_size > 1 and (quantity % lot_size) != 0:
            raise ZebuBrokerError(f"Quantity {quantity} is not a multiple of lot_size {lot_size}")

        prc_str = "0" if price_type in ("MKT", "SL-MKT") else str(round_to_tick(Decimal(str(price)), tick_size))
        jdata: Dict[str, Any] = {
            "uid": uid,
            "actid": actid,
            "exch": exchange,
            "tsym": tradingsymbol,
            "qty": str(quantity),
            "prc": prc_str,
            "prd": product_type,
            "trantype": transaction_type,
            "prctyp": price_type,
            "ret": retention,
            "dscqty": "0",
            "ordersource": "API",
        }
        if trigger_price and Decimal(str(trigger_price)) > 0:
            jdata["trgprc"] = str(round_to_tick(Decimal(str(trigger_price)), tick_size))
        if remarks:
            jdata["remarks"] = remarks[:50]

        res = await self.auth.post_authenticated("PlaceOrder", jdata)
        if not isinstance(res, dict) or res.get("stat") != "Ok":
            emsg = res.get("emsg") if isinstance(res, dict) else str(res)
            raise ZebuBrokerError(f"PlaceOrder failed: {emsg}")
        return res

    async def get_single_order_history(self, broker_order_id: str) -> List[Dict[str, Any]]:
        """Calls POST /SingleOrdHist to inspect immediate exchange rejection, fillshares, and avgprc."""
        uid, _ = self._require_session()
        res = await self.auth.post_authenticated(
            "SingleOrdHist",
            {"uid": uid, "norenordno": str(broker_order_id)},
        )
        if isinstance(res, list):
            return res
        if isinstance(res, dict) and res.get("stat") == "Not_Ok":
            return []
        return []

    async def modify_order(
        self,
        broker_order_id: str,
        exchange: str,
        tradingsymbol: str,
        quantity: int,
        price_type: str,
        price: Decimal = Decimal("0"),
        trigger_price: Decimal = Decimal("0"),
        tick_size: Decimal = Decimal("0.05"),
    ) -> Dict[str, Any]:
        uid, _ = self._require_session()
        prc_str = "0" if price_type in ("MKT", "SL-MKT") else str(round_to_tick(Decimal(str(price)), tick_size))
        jdata: Dict[str, Any] = {
            "uid": uid,
            "norenordno": str(broker_order_id),
            "exch": exchange,
            "tsym": tradingsymbol,
            "qty": str(quantity),
            "prctyp": price_type,
            "prc": prc_str,
        }
        if trigger_price and Decimal(str(trigger_price)) > 0:
            jdata["trgprc"] = str(round_to_tick(Decimal(str(trigger_price)), tick_size))

        res = await self.auth.post_authenticated("ModifyOrder", jdata)
        if not isinstance(res, dict) or res.get("stat") != "Ok":
            emsg = res.get("emsg") if isinstance(res, dict) else str(res)
            raise ZebuBrokerError(f"ModifyOrder failed: {emsg}")
        return res

    async def cancel_order(self, broker_order_id: str) -> Dict[str, Any]:
        uid, _ = self._require_session()
        res = await self.auth.post_authenticated(
            "CancelOrder",
            {"uid": uid, "norenordno": str(broker_order_id)},
        )
        if not isinstance(res, dict) or res.get("stat") != "Ok":
            emsg = res.get("emsg") if isinstance(res, dict) else str(res)
            raise ZebuBrokerError(f"CancelOrder failed: {emsg}")
        return res

    async def get_order_book(self) -> List[Dict[str, Any]]:
        uid, _ = self._require_session()
        res = await self.auth.post_authenticated("OrderBook", {"uid": uid})
        if isinstance(res, list):
            return res
        if isinstance(res, dict) and res.get("stat") == "Not_Ok":
            if "no data" in str(res.get("emsg", "")).lower():
                return []
            raise ZebuBrokerError(f"OrderBook failed: {res.get('emsg', res)}")
        return []

    async def get_trade_book(self) -> List[Dict[str, Any]]:
        uid, actid = self._require_session()
        res = await self.auth.post_authenticated("TradeBook", {"uid": uid, "actid": actid})
        if isinstance(res, list):
            return res
        if isinstance(res, dict) and res.get("stat") == "Not_Ok":
            if "no data" in str(res.get("emsg", "")).lower():
                return []
            raise ZebuBrokerError(f"TradeBook failed: {res.get('emsg', res)}")
        return []

    async def get_positions(self) -> List[Dict[str, Any]]:
        uid, actid = self._require_session()
        res = await self.auth.post_authenticated("PositionBook", {"uid": uid, "actid": actid})
        if isinstance(res, list):
            return res
        if isinstance(res, dict) and res.get("stat") == "Not_Ok":
            if "no data" in str(res.get("emsg", "")).lower():
                return []
            raise ZebuBrokerError(f"PositionBook failed: {res.get('emsg', res)}")
        return []

    async def get_limits(self) -> Dict[str, Any]:
        uid, actid = self._require_session()
        res = await self.auth.post_authenticated("Limits", {"uid": uid, "actid": actid})
        if isinstance(res, dict) and res.get("stat") == "Ok":
            return res
        raise ZebuBrokerError(f"Limits failed: {res}")

    async def search_scrip(self, exchange: str, search_text: str) -> List[Dict[str, Any]]:
        uid, _ = self._require_session()
        res = await self.auth.post_authenticated(
            "SearchScrip",
            {"uid": uid, "exch": exchange, "stext": search_text},
        )
        if isinstance(res, dict) and res.get("stat") == "Ok":
            return res.get("values", [])
        return []

    async def get_quotes(self, exchange: str, token: str) -> Dict[str, Any]:
        uid, _ = self._require_session()
        res = await self.auth.post_authenticated(
            "GetQuotes",
            {"uid": uid, "exch": exchange, "token": str(token)},
        )
        if isinstance(res, dict) and res.get("stat") == "Ok":
            return res
        raise ZebuBrokerError(f"GetQuotes failed: {res}")
