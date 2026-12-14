from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo

import httpx
import pyotp

from app.config import get_settings

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")
UTC = timezone.utc


def next_0600_ist_utc(now_utc: Optional[datetime] = None) -> datetime:
    """Computes the next 06:00:00 AM IST boundary and normalizes it to UTC."""
    base_ist = (now_utc or datetime.now(UTC)).astimezone(IST)
    today_6am = datetime.combine(base_ist.date(), time(6, 0, 0), tzinfo=IST)
    if base_ist >= today_6am:
        target_ist = today_6am + timedelta(days=1)
    else:
        target_ist = today_6am
    return target_ist.astimezone(UTC)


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
    actid: str
    vendor_code: str
    susertoken: str
    logged_in_at: datetime
    expires_at: datetime  # Next 06:00 AM IST in UTC
    broker_name: str = "ZEBU_MAIN"
    is_active: bool = True


class ZebuAuthError(Exception):
    pass


class ZebuSessionExpiredError(Exception):
    pass


class ZebuAuthService:
    """
    Production-grade Zebu MYNT / NorenOMS authentication & session manager.
    - Uses POST /QuickAuth with raw jData=<compact_json> and parses JSON even on HTTP >= 400.
    - Enforces 06:00 AM IST expiry (normalized to UTC).
    - Supports optional static-IP egress proxy (HTTP_PROXY / HTTPS_PROXY).
    - Supports session restoration on startup and cloning across strategy keys without re-calling QuickAuth.
    - Never logs passwords, secrets, or session tokens.
    """

    def __init__(self, base_url: Optional[str] = None, timeout: float = 15.0) -> None:
        self.settings = get_settings()
        self.base_url = (base_url or self.settings.zebu_rest_url).rstrip("/")
        self.timeout = timeout
        self._session: Optional[ZebuSession] = None
        self._credentials: Optional[ZebuCredentials] = None

    def _make_client(self) -> httpx.AsyncClient:
        proxy = self.settings.effective_zebu_proxy
        kwargs: Dict[str, Any] = {"timeout": self.timeout}
        if proxy:
            kwargs["proxy"] = proxy
        return httpx.AsyncClient(**kwargs)

    def get_active_session(self) -> Optional[ZebuSession]:
        """Returns active session or automatically marks it disconnected if past 06:00 AM IST."""
        if not self._session or not self._session.is_active:
            return None
        now_utc = datetime.now(UTC)
        exp = self._session.expires_at
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=UTC)
        if now_utc >= exp:
            logger.info("Zebu session expired at 06:00 AM IST boundary; marking disconnected")
            self._session.is_active = False
            return None
        return self._session

    @property
    def session(self) -> Optional[ZebuSession]:
        return self.get_active_session()

    @property
    def is_connected(self) -> bool:
        return self.get_active_session() is not None

    def restore_session(
        self,
        *,
        client_id: str,
        actid: str,
        vendor_code: str,
        susertoken: str,
        logged_in_at: datetime,
        expires_at: datetime,
        broker_name: str = "ZEBU_MAIN",
    ) -> Optional[ZebuSession]:
        """Restores an unexpired persisted session on server startup without re-calling QuickAuth."""
        exp = expires_at if expires_at.tzinfo else expires_at.replace(tzinfo=UTC)
        if datetime.now(UTC) >= exp:
            return None
        self._session = ZebuSession(
            client_id=client_id.strip().upper(),
            actid=(actid or client_id).strip().upper(),
            vendor_code=vendor_code.strip().upper(),
            susertoken=susertoken,
            logged_in_at=logged_in_at,
            expires_at=exp,
            broker_name=broker_name,
            is_active=True,
        )
        return self._session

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
            return cleaned

    async def login(self, creds: ZebuCredentials, broker_name: str = "ZEBU_MAIN") -> ZebuSession:
        """Authenticates against Zebu MYNT /QuickAuth (exact NorenOMS raw jData format)."""
        uid = creds.client_id.strip().upper()
        vc = creds.vendor_code.strip().upper()
        pwd = creds.password.strip()
        base_key = creds.base_key.strip()
        imei = (creds.imei or "abc1234").strip() or "abc1234"

        factor2 = self._resolve_totp(creds.totp_secret)
        pwd_hash = self._sha256(pwd)
        appkey_candidates = [
            self._sha256(f"{uid}|{base_key}"),
            base_key,
            self._sha256(base_key),
            self._sha256(f"{uid.lower()}|{base_key}"),
        ]
        if vc != uid:
            appkey_candidates.append(self._sha256(f"{vc}|{base_key}"))
        # Deduplicate while preserving order
        appkey_candidates = list(dict.fromkeys(appkey_candidates))

        url = f"{self.base_url}/QuickAuth"
        data: Dict[str, Any] = {}
        last_status = 400

        async with self._make_client() as client:
            for idx, appkey_val in enumerate(appkey_candidates):
                payload = {
                    "apkversion": "1.0.0",
                    "uid": uid,
                    "pwd": pwd_hash,
                    "factor2": factor2,
                    "vc": vc,
                    "appkey": appkey_val,
                    "imei": imei,
                    "source": "API",
                }
                raw_body = f"jData={json.dumps(payload, separators=(',', ':'))}"
                resp = await client.post(
                    url,
                    content=raw_body.encode("utf-8"),
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
                last_status = resp.status_code
                try:
                    data = resp.json()
                except Exception:
                    if resp.status_code >= 400:
                        raise ZebuAuthError(f"Zebu HTTP {resp.status_code}: {resp.text[:200]}")
                    raise ZebuAuthError(f"Unexpected non-JSON response (HTTP {resp.status_code})")

                if data.get("stat") == "Ok" and data.get("susertoken"):
                    break
                emsg_check = str(data.get("emsg", "")).lower()
                if "invalid app key" not in emsg_check or idx == len(appkey_candidates) - 1:
                    break

        if data.get("stat") != "Ok" or not data.get("susertoken"):
            emsg = data.get("emsg") or f"Zebu rejected login (HTTP {last_status})"
            if "invalid app key" in emsg.lower():
                emsg = (
                    f"{emsg}. Verify API Secret, Vendor Code ({vc}), Client ID ({uid}), "
                    f"and Static IP whitelist in mynt.zebuetrade.com."
                )
            logger.warning("Zebu authentication rejected for client %s: %s", uid, emsg)
            raise ZebuAuthError(emsg)

        now_utc = datetime.now(UTC)
        actid = str(data.get("actid") or uid).strip().upper()
        self._credentials = creds
        self._session = ZebuSession(
            client_id=uid,
            actid=actid,
            vendor_code=vc,
            susertoken=str(data["susertoken"]),
            logged_in_at=now_utc,
            expires_at=next_0600_ist_utc(now_utc),
            broker_name=broker_name,
            is_active=True,
        )
        logger.info("Zebu session established for client %s (expires %s)", uid, self._session.expires_at.isoformat())
        return self._session

    async def logout(self) -> None:
        active = self.get_active_session()
        if active:
            try:
                await self.post_authenticated("Logout", {"uid": active.client_id})
            except Exception as exc:
                logger.warning("Zebu logout request returned error: %s", type(exc).__name__)
        if self._session:
            self._session.is_active = False
        self._session = None

    async def post_authenticated(self, endpoint: str, jdata: Dict[str, Any]) -> Any:
        """Executes an authenticated NorenOMS POST with raw jData & jKey, parsing JSON on HTTP >= 400."""
        active = self.get_active_session()
        if not active:
            raise ZebuSessionExpiredError("Zebu broker is not connected or session expired at 06:00 IST")

        url = f"{self.base_url}/{endpoint.lstrip('/')}"
        raw_body = f"jData={json.dumps(jdata, separators=(',', ':'))}&jKey={active.susertoken}"

        async with self._make_client() as client:
            resp = await client.post(
                url,
                content=raw_body.encode("utf-8"),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            if resp.status_code == 401:
                active.is_active = False
                raise ZebuSessionExpiredError("Zebu session unauthorized (HTTP 401)")
            try:
                data = resp.json()
            except Exception:
                if resp.status_code >= 400:
                    raise ZebuAuthError(f"Zebu HTTP {resp.status_code} on {endpoint}: {resp.text[:200]}")
                raise ZebuAuthError(f"Unexpected non-JSON response on {endpoint} (HTTP {resp.status_code})")

        if isinstance(data, dict) and data.get("stat") == "Not_Ok":
            emsg = str(data.get("emsg", ""))
            if "session" in emsg.lower() or ("invalid" in emsg.lower() and "key" in emsg.lower()):
                active.is_active = False
                raise ZebuSessionExpiredError(emsg)
        return data

    async def test_connection(self) -> Dict[str, Any]:
        active = self.get_active_session()
        if not active:
            return {"connected": False, "message": "Not connected or session expired"}
        try:
            data = await self.post_authenticated(
                "Limits",
                {"uid": active.client_id, "actid": active.actid},
            )
            if isinstance(data, dict) and data.get("stat") == "Ok":
                return {"connected": True, "message": "Zebu session verified", "expires_at": active.expires_at.isoformat()}
            return {"connected": False, "message": str(data.get("emsg", "Verification failed"))}
        except Exception as exc:
            return {"connected": False, "message": str(exc)}
