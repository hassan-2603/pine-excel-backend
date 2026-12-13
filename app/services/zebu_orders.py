from __future__ import annotations

import logging
from decimal import Decimal
from typing import Any, Dict, List, Optional

from app.services.zebu_auth import ZebuAuthService

logger = logging.getLogger(__name__)


class ZebuBrokerError(Exception):
    pass


class ZebuOrdersService:
    """
    Zebu MYNT / NorenOMS REST order, account, and quote interface.
    Implements PlaceOrder, ModifyOrder, CancelOrder, OrderBook, TradeBook,
    PositionBook, Limits, SearchScrip, and GetQuotes.
    """

    def __init__(self, auth: ZebuAuthService) -> None:
        self.auth = auth

    def _require_client_id(self) -> str:
        if not self.auth.session or not self.auth.is_connected:
            raise ZebuBrokerError("Zebu broker session is not connected")
        return self.auth.session.client_id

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
    ) -> Dict[str, Any]:
        uid = self._require_client_id()
        jdata: Dict[str, Any] = {
            "uid": uid,
            "actid": uid,
            "exch": exchange,
            "tsym": tradingsymbol,
            "qty": str(quantity),
            "prc": str(price),
            "prd": product_type,
            "trantype": transaction_type,
            "prctyp": price_type,
            "ret": retention,
            "dscqty": "0",
            "ordersource": "API",
        }
        if trigger_price and trigger_price > 0:
            jdata["trgprc"] = str(trigger_price)
        if remarks:
            jdata["remarks"] = remarks[:50]

        res = await self.auth.post_authenticated("PlaceOrder", jdata)
        if not isinstance(res, dict) or res.get("stat") != "Ok":
            raise ZebuBrokerError(f"PlaceOrder failed: {res}")
        return res

    async def modify_order(
        self,
        broker_order_id: str,
        exchange: str,
        tradingsymbol: str,
        quantity: int,
        price_type: str,
        price: Decimal = Decimal("0"),
        trigger_price: Decimal = Decimal("0"),
    ) -> Dict[str, Any]:
        uid = self._require_client_id()
        jdata: Dict[str, Any] = {
            "uid": uid,
            "norenordno": broker_order_id,
            "exch": exchange,
            "tsym": tradingsymbol,
            "qty": str(quantity),
            "prctyp": price_type,
            "prc": str(price),
        }
        if trigger_price and trigger_price > 0:
            jdata["trgprc"] = str(trigger_price)

        res = await self.auth.post_authenticated("ModifyOrder", jdata)
        if not isinstance(res, dict) or res.get("stat") != "Ok":
            raise ZebuBrokerError(f"ModifyOrder failed: {res}")
        return res

    async def cancel_order(self, broker_order_id: str) -> Dict[str, Any]:
        uid = self._require_client_id()
        res = await self.auth.post_authenticated(
            "CancelOrder",
            {"uid": uid, "norenordno": broker_order_id},
        )
        if not isinstance(res, dict) or res.get("stat") != "Ok":
            raise ZebuBrokerError(f"CancelOrder failed: {res}")
        return res

    async def get_order_book(self) -> List[Dict[str, Any]]:
        uid = self._require_client_id()
        res = await self.auth.post_authenticated("OrderBook", {"uid": uid})
        if isinstance(res, list):
            return res
        if isinstance(res, dict) and res.get("stat") == "Not_Ok":
            # Noren returns Not_Ok when no orders exist for the day
            if "no data" in str(res.get("emsg", "")).lower():
                return []
            raise ZebuBrokerError(f"OrderBook failed: {res}")
        return []

    async def get_trade_book(self) -> List[Dict[str, Any]]:
        uid = self._require_client_id()
        res = await self.auth.post_authenticated("TradeBook", {"uid": uid, "actid": uid})
        if isinstance(res, list):
            return res
        if isinstance(res, dict) and res.get("stat") == "Not_Ok":
            if "no data" in str(res.get("emsg", "")).lower():
                return []
            raise ZebuBrokerError(f"TradeBook failed: {res}")
        return []

    async def get_positions(self) -> List[Dict[str, Any]]:
        uid = self._require_client_id()
        res = await self.auth.post_authenticated("PositionBook", {"uid": uid, "actid": uid})
        if isinstance(res, list):
            return res
        if isinstance(res, dict) and res.get("stat") == "Not_Ok":
            if "no data" in str(res.get("emsg", "")).lower():
                return []
            raise ZebuBrokerError(f"PositionBook failed: {res}")
        return []

    async def get_limits(self) -> Dict[str, Any]:
        uid = self._require_client_id()
        res = await self.auth.post_authenticated("Limits", {"uid": uid, "actid": uid})
        if isinstance(res, dict) and res.get("stat") == "Ok":
            return res
        raise ZebuBrokerError(f"Limits failed: {res}")

    async def search_scrip(self, exchange: str, search_text: str) -> List[Dict[str, Any]]:
        uid = self._require_client_id()
        res = await self.auth.post_authenticated(
            "SearchScrip",
            {"uid": uid, "exch": exchange, "stext": search_text},
        )
        if isinstance(res, dict) and res.get("stat") == "Ok":
            return res.get("values", [])
        return []

    async def get_quotes(self, exchange: str, token: str) -> Dict[str, Any]:
        uid = self._require_client_id()
        res = await self.auth.post_authenticated(
            "GetQuotes",
            {"uid": uid, "exch": exchange, "token": token},
        )
        if isinstance(res, dict) and res.get("stat") == "Ok":
            return res
        raise ZebuBrokerError(f"GetQuotes failed: {res}")
