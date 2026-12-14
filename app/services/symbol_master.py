from __future__ import annotations

import csv
import io
import logging
import zipfile
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Dict, List, Optional, Tuple

import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)

MASTER_FILES = (
    "NSE_symbols.txt.zip",
    "NFO_symbols.txt.zip",
    "BSE_symbols.txt.zip",
    "BFO_symbols.txt.zip",
)


@dataclass(frozen=True)
class InstrumentRecord:
    exchange: str
    token: str
    trading_symbol: str
    underlying: str
    expiry_date: Optional[date]
    strike: Optional[Decimal]
    option_type: Optional[str]  # "CE", "PE", or None
    lot_size: int
    tick_size: Decimal


def _parse_expiry(raw: str) -> Optional[date]:
    raw = (raw or "").strip()
    if not raw:
        return None
    for fmt in ("%d-%b-%Y", "%d-%B-%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return None


def _parse_decimal(raw: str, default: Optional[Decimal] = None) -> Optional[Decimal]:
    raw = (raw or "").strip()
    if not raw:
        return default
    try:
        return Decimal(raw)
    except InvalidOperation:
        return default


class SymbolMasterService:
    """
    Downloads and indexes Noren/Shoonya symbol masters from https://api.shoonya.com
    (NSE, NFO, BSE, BFO) for exact token, lot_size, and tick_size resolution.
    """

    def __init__(self, base_url: Optional[str] = None) -> None:
        settings = get_settings()
        self.base_url = (base_url or settings.symbol_masters_base_url).rstrip("/")
        self._by_exch_tsym: Dict[Tuple[str, str], InstrumentRecord] = {}
        self._by_exch_token: Dict[Tuple[str, str], InstrumentRecord] = {}
        self.last_synced_at: Optional[datetime] = None

    @property
    def count(self) -> int:
        return len(self._by_exch_tsym)

    async def sync_all(self, timeout: float = 30.0) -> int:
        new_by_tsym: Dict[Tuple[str, str], InstrumentRecord] = {}
        new_by_tok: Dict[Tuple[str, str], InstrumentRecord] = {}

        async with httpx.AsyncClient(timeout=timeout) as client:
            for fname in MASTER_FILES:
                url = f"{self.base_url}/{fname}"
                try:
                    resp = await client.get(url)
                    resp.raise_for_status()
                    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
                        for name in zf.namelist():
                            if not name.endswith(".txt"):
                                continue
                            text = zf.read(name).decode("utf-8", errors="replace")
                            self._parse_csv(text, new_by_tsym, new_by_tok)
                except Exception as exc:
                    logger.warning("Failed to sync symbol master %s: %s", fname, exc)

        if new_by_tsym:
            self._by_exch_tsym = new_by_tsym
            self._by_exch_token = new_by_tok
            self.last_synced_at = datetime.now()
            logger.info("Synced %d symbol master records", len(new_by_tsym))
        return len(self._by_exch_tsym)

    @staticmethod
    def _parse_csv(
        text: str,
        by_tsym: Dict[Tuple[str, str], InstrumentRecord],
        by_tok: Dict[Tuple[str, str], InstrumentRecord],
    ) -> None:
        reader = csv.DictReader(io.StringIO(text))
        for row in reader:
            exch = (row.get("Exchange") or "").strip().upper()
            token = (row.get("Token") or "").strip()
            tsym = (row.get("TradingSymbol") or "").strip().upper()
            if not exch or not token or not tsym:
                continue

            underlying = (row.get("Symbol") or tsym).strip().upper()
            expiry = _parse_expiry(row.get("Expiry") or "")
            strike = _parse_decimal(row.get("StrikePrice") or "")
            opt_type_raw = (row.get("OptionType") or "").strip().upper()
            opt_type = opt_type_raw if opt_type_raw in ("CE", "PE") else None
            try:
                lot_size = max(1, int(float((row.get("LotSize") or "1").strip())))
            except ValueError:
                lot_size = 1
            tick_size = _parse_decimal(row.get("TickSize") or "0.05", Decimal("0.05")) or Decimal("0.05")

            rec = InstrumentRecord(
                exchange=exch,
                token=token,
                trading_symbol=tsym,
                underlying=underlying,
                expiry_date=expiry,
                strike=strike,
                option_type=opt_type,
                lot_size=lot_size,
                tick_size=tick_size,
            )
            by_tsym[(exch, tsym)] = rec
            by_tok[(exch, token)] = rec

    def get_by_symbol(self, exchange: str, trading_symbol: str) -> Optional[InstrumentRecord]:
        return self._by_exch_tsym.get((exchange.upper().strip(), trading_symbol.upper().strip()))

    def get_by_token(self, exchange: str, token: str) -> Optional[InstrumentRecord]:
        return self._by_exch_token.get((exchange.upper().strip(), str(token).strip()))
