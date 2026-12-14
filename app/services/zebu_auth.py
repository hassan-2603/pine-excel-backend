from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo

import httpx
import pyotp

from app.config import get_settings

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")


@dataclass
class ZebuCredentials:
    client_id: str
    password: str
    base_key: str
    totp_secret: str
    vendor_code: str
    imei: str = "abc1234"


@dataclass
class ZebuSession:
    client_id: str
    vendor_code: str
    susertoken: str
    logged_in_at: datetime
    expires_at: datetime
    is_active: bool = True


class ZebuAuthError(Exception):
    pass


class ZebuSessionExpiredError(Exception):
    pass


class ZebuAuthService:
    """
    Official Zebu MYNT / NorenOMS authentication & session manager.
    Uses POST /QuickAuth with SHA-256 hashed password & appkey (SHA256(uid|base_key)) and TOTP factor2.
    Never logs credentials, secrets, or session tokens.
    """

    def __init__(self, base_url: Optional[str] = None, timeout: float = 15.0) -> None:
        settings = get_settings()
        self.base_url = (base_url or settings.zebu_rest_url).rstrip("/")
        self.timeout = timeout
        self._session: Optional[ZebuSession] = None
        self._credentials: Optional[ZebuCredentials] = None

    @property
    def session(self) -> Optional[ZebuSession]:
        return self._session

    @property
    def is_connected(self) -> bool:
        if not self._session or not self._session.is_active:
            return False
        return datetime.now(IST) < self._session.expires_at

    @staticmethod
    def _sha256(value: str) -> str:
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    @staticmethod
    def _resolve_totp(totp_secret_or_code: str) -> str:
        cleaned = totp_secret_or_code.strip().replace(" ", "")
        if cleaned.isdigit() and len(cleaned) == 6:
            return cleaned
        try:
            return pyotp.TOTP(cleaned.upper()).now()
        except Exception:
            # Fallback if user supplied DOB/PAN as factor2
            return cleaned

    async def login(self, creds: ZebuCredentials) -> ZebuSession:
        """Authenticates against Zebu MYNT /QuickAuth endpoint."""
        uid = creds.client_id.strip().upper()
        vc = creds.vendor_code.strip()
        pwd = creds.password.strip()
        base_key = creds.base_key.strip()

        factor2 = self._resolve_totp(creds.totp_secret)
        pwd_hash = self._sha256(pwd)
        appkey_hash = self._sha256(f"{uid}|{base_key}")

        payload = {
            "apkversion": "1.0.0",
            "uid": uid,
            "pwd": pwd_hash,
            "factor2": factor2,
            "vc": vc,
            "appkey": appkey_hash,
            "imei": creds.imei,
            "source": "API",
        }

        url = f"{self.base_url}/QuickAuth"
        form_data = {"jData": json.dumps(payload, separators=(",", ":"))}

        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.post(url, data=form_data)
            try:
                data = resp.json()
            except Exception:
                resp.raise_for_status()
                raise ZebuAuthError(f"Unexpected non-JSON response (HTTP {resp.status_code})")

        if data.get("stat") != "Ok" or not data.get("susertoken"):
            emsg = data.get("emsg") or f"Zebu rejected login (HTTP {resp.status_code})"
            logger.warning("Zebu authentication rejected for client %s: %s", uid, emsg)
            raise ZebuAuthError(emsg)

        now = datetime.now(IST)
        # Noren sessions expire at end of trading day / ~12h
        self._credentials = creds
        self._session = ZebuSession(
            client_id=uid,
            vendor_code=vc,
            susertoken=data["susertoken"],
            logged_in_at=now,
            expires_at=now + timedelta(hours=12),
            is_active=True,
        )
        logger.info("Zebu session established for client %s", uid)
        return self._session

    async def logout(self) -> None:
        if self._session and self._session.is_active:
            try:
                await self.post_authenticated("Logout", {"uid": self._session.client_id})
            except Exception as exc:
                logger.warning("Zebu logout request returned error: %s", type(exc).__name__)
        if self._session:
            self._session.is_active = False
        self._session = None

    async def post_authenticated(self, endpoint: str, jdata: Dict[str, Any]) -> Any:
        """Executes an authenticated NorenOMS POST request with URL-encoded jData and jKey."""
        if not self._session or not self._session.is_active:
            raise ZebuSessionExpiredError("Zebu broker is not connected")

        url = f"{self.base_url}/{endpoint.lstrip('/')}"
        form_data = {
            "jData": json.dumps(jdata, separators=(",", ":")),
            "jKey": self._session.susertoken,
        }

        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.post(url, data=form_data)
            if resp.status_code == 401:
                self._session.is_active = False
                raise ZebuSessionExpiredError("Zebu session unauthorized (HTTP 401)")
            try:
                data = resp.json()
            except Exception:
                resp.raise_for_status()
                raise ZebuAuthError(f"Unexpected non-JSON response (HTTP {resp.status_code})")

        if isinstance(data, dict) and data.get("stat") == "Not_Ok":
            emsg = str(data.get("emsg", ""))
            if "session" in emsg.lower() or ("invalid" in emsg.lower() and "key" in emsg.lower()):
                self._session.is_active = False
                raise ZebuSessionExpiredError(emsg)
        return data

    async def test_connection(self) -> Dict[str, Any]:
        """Verifies session health by fetching account limits."""
        if not self._session or not self._session.is_active:
            return {"connected": False, "message": "Not connected"}
        try:
            data = await self.post_authenticated(
                "Limits",
                {"uid": self._session.client_id, "actid": self._session.client_id},
            )
            if isinstance(data, dict) and data.get("stat") == "Ok":
                return {"connected": True, "message": "Zebu session verified"}
            return {"connected": False, "message": str(data.get("emsg", "Verification failed"))}
        except Exception as exc:
            return {"connected": False, "message": str(exc)}
