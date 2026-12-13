from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Dict, List

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.entities import ActivePositionRecord, SystemEventRecord
from app.services.zebu_auth import ZebuAuthService
from app.services.zebu_orders import ZebuOrdersService

logger = logging.getLogger(__name__)


@dataclass
class ReconciliationReport:
    ok: bool
    recovered_open_trades: int
    broker_positions_checked: int
    mismatches: List[str]


class ReconciliationService:
    """
    Reconciles persisted active trades in PostgreSQL against live Zebu broker
    PositionBook & OrderBook on startup and after exits.
    Prevents duplicate positions across server restarts.
    """

    def __init__(self, auth: ZebuAuthService, orders: ZebuOrdersService) -> None:
        self.auth = auth
        self.orders = orders

    async def reconcile_on_startup(self, db: AsyncSession) -> ReconciliationReport:
        open_states = ("ACTIVE", "TRAILING", "FINAL_TARGET_REACHED")
        stmt = select(ActivePositionRecord).where(ActivePositionRecord.state.in_(open_states))
        result = await db.execute(stmt)
        open_trades = list(result.scalars().all())

        mismatches: List[str] = []
        broker_checked = 0

        live_trades = [t for t in open_trades if t.trading_mode == "LIVE"]
        if live_trades and self.auth.is_connected:
            try:
                broker_positions = await self.orders.get_positions()
                broker_checked = len(broker_positions)
                broker_qty_map: Dict[str, int] = {}
                for bp in broker_positions:
                    tsym = str(bp.get("tsym", ""))
                    netqty = int(bp.get("netqty", 0) or 0)
                    broker_qty_map[tsym] = broker_qty_map.get(tsym, 0) + netqty

                for trade in live_trades:
                    actual_qty = abs(broker_qty_map.get(trade.contract_symbol, 0))
                    if actual_qty != trade.filled_quantity:
                        mismatches.append(
                            f"Trade {trade.trade_id} ({trade.contract_symbol}): "
                            f"DB qty={trade.filled_quantity} vs Broker netqty={actual_qty}"
                        )
            except Exception as exc:
                mismatches.append(f"Broker reconciliation query failed: {exc}")

        db.add(
            SystemEventRecord(
                severity="WARNING" if mismatches else "INFO",
                category="RECONCILIATION",
                message=(
                    f"Startup reconciliation finished: {len(open_trades)} open trade(s) recovered, "
                    f"{len(mismatches)} mismatch(es)."
                ),
                details={"mismatches": mismatches, "broker_positions_checked": broker_checked},
            )
        )
        await db.commit()

        return ReconciliationReport(
            ok=len(mismatches) == 0,
            recovered_open_trades=len(open_trades),
            broker_positions_checked=broker_checked,
            mismatches=mismatches,
        )
