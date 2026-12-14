from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Dict, List, Optional, Sequence
from zoneinfo import ZoneInfo

from app.services.excel_engine import LevelPoint

IST = ZoneInfo("Asia/Kolkata")


class TradeDirection(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


class FinalTargetRule(str, Enum):
    EXIT_AT_FINAL_TARGET = "EXIT_AT_FINAL_TARGET"
    HOLD_WITH_TRAILING_SL = "HOLD_WITH_TRAILING_SL"


class TradeLifecycleState(str, Enum):
    PENDING_ENTRY = "PENDING_ENTRY"
    ACTIVE = "ACTIVE"
    TRAILING = "TRAILING"
    FINAL_TARGET_REACHED = "FINAL_TARGET_REACHED"
    CLOSED_SL = "CLOSED_SL"
    CLOSED_FINAL_TARGET = "CLOSED_FINAL_TARGET"
    CLOSED_TIME_EXIT = "CLOSED_TIME_EXIT"
    CLOSED_EMERGENCY = "CLOSED_EMERGENCY"
    CANCELLED = "CANCELLED"


@dataclass(frozen=True)
class LevelTransitionEvent:
    trade_id: str
    transition_seq: int
    event_type: str  # "TARGET_ACHIEVED", "STOP_LOSS_HIT", "FINAL_TARGET_HIT"
    trigger_price: Decimal
    previous_level_index: int
    new_level_index: int
    previous_level_price: Decimal
    new_level_price: Decimal
    old_stop_loss: Decimal
    new_stop_loss: Decimal
    old_target: Optional[Decimal]
    new_target: Optional[Decimal]
    timestamp: datetime


class SequentialLevelManager:
    """
    Explicit sequential level-based target & stop-loss state machine.

    Core Principle (BUY ascending):
        Initial: current = L[k], SL = L[k-1], Target = L[k+1]
        When Target (L[k+1]) is reached:
            new_current = L[k+1]
            new_SL      = L[k]
            new_Target  = L[k+2]

    Core Principle (SELL descending):
        Initial: current = L[k], SL = L[k+1], Target = L[k-1]
        When Target (L[k-1]) is reached:
            new_current = L[k-1]
            new_SL      = L[k]
            new_Target  = L[k-2]

    Strict Invariants:
    - Never skips a level (multi-level gap ticks step one level at a time).
    - Never moves stop-loss backwards.
    - Never allows target == stop-loss.
    - Never selects an index outside [0, len(ladder)-1].
    - Idempotent against duplicate ticks / timestamps.
    - Fully serializable for exact post-restart recovery.
    """

    def __init__(
        self,
        trade_id: str,
        direction: TradeDirection,
        ladder: Sequence[LevelPoint],
        initial_level_index: int,
        final_target_rule: FinalTargetRule = FinalTargetRule.EXIT_AT_FINAL_TARGET,
        final_target_index: Optional[int] = None,
        sl_levels_below: int = 1,
    ) -> None:
        if len(ladder) < 3:
            raise ValueError("Level ladder must contain at least 3 levels (SL, current, target)")

        # Verify strict ascending order
        for idx in range(len(ladder) - 1):
            if ladder[idx].price >= ladder[idx + 1].price:
                raise ValueError("Unified level ladder must be strictly ascending")

        self.trade_id = trade_id
        self.direction = direction
        self.ladder: List[LevelPoint] = list(ladder)
        self.final_target_rule = final_target_rule
        sl_offset = max(1, int(sl_levels_below))

        if not (0 <= initial_level_index < len(self.ladder)):
            raise ValueError(f"Initial level index {initial_level_index} out of bounds")

        if direction == TradeDirection.BUY:
            if initial_level_index == 0:
                raise ValueError("BUY trade cannot start at index 0 (no lower stop-loss level)")
            if initial_level_index == len(self.ladder) - 1:
                raise ValueError("BUY trade cannot start at last index (no higher target level)")
            self.final_target_index = (
                min(final_target_index, len(self.ladder) - 1)
                if final_target_index is not None
                else len(self.ladder) - 1
            )
            if self.final_target_index <= initial_level_index:
                raise ValueError("BUY final_target_index must be strictly above initial_level_index")
            self.current_index = initial_level_index
            self.stop_loss_index = max(0, initial_level_index - sl_offset)
            self.target_index: Optional[int] = initial_level_index + 1
        else:
            if initial_level_index == len(self.ladder) - 1:
                raise ValueError("SELL trade cannot start at last index (no higher stop-loss level)")
            if initial_level_index == 0:
                raise ValueError("SELL trade cannot start at index 0 (no lower target level)")
            self.final_target_index = (
                max(final_target_index, 0)
                if final_target_index is not None
                else 0
            )
            if self.final_target_index >= initial_level_index:
                raise ValueError("SELL final_target_index must be strictly below initial_level_index")
            self.current_index = initial_level_index
            self.stop_loss_index = min(len(self.ladder) - 1, initial_level_index + sl_offset)
            self.target_index = initial_level_index - 1

        self.initial_level_index = initial_level_index
        self.state: TradeLifecycleState = TradeLifecycleState.ACTIVE
        self.transitions: List[LevelTransitionEvent] = []
        self._last_processed_tick_key: Optional[str] = None
        self._assert_invariants()

    @property
    def current_level(self) -> LevelPoint:
        return self.ladder[self.current_index]

    @property
    def stop_loss_level(self) -> LevelPoint:
        return self.ladder[self.stop_loss_index]

    @property
    def target_level(self) -> Optional[LevelPoint]:
        return self.ladder[self.target_index] if self.target_index is not None else None

    @property
    def final_target_level(self) -> LevelPoint:
        return self.ladder[self.final_target_index]

    @property
    def transition_count(self) -> int:
        return sum(1 for t in self.transitions if t.event_type in ("TARGET_ACHIEVED", "FINAL_TARGET_HIT"))

    def _assert_invariants(self) -> None:
        n = len(self.ladder)
        assert 0 <= self.current_index < n, "current_index out of range"
        assert 0 <= self.stop_loss_index < n, "stop_loss_index out of range"
        if self.target_index is not None:
            assert 0 <= self.target_index < n, "target_index out of range"
            assert self.target_index != self.stop_loss_index, "Target and SL cannot be the same level"
            if self.direction == TradeDirection.BUY:
                assert self.stop_loss_index < self.current_index < self.target_index
            else:
                assert self.target_index < self.current_index < self.stop_loss_index
        else:
            if self.direction == TradeDirection.BUY:
                assert self.stop_loss_index < self.current_index
            else:
                assert self.current_index < self.stop_loss_index

    @staticmethod
    def find_starting_level_index(
        ladder: Sequence[LevelPoint],
        entry_price: Decimal,
        direction: TradeDirection,
    ) -> int:
        """
        Determines the exact starting level index in the ladder for a given entry price.
        If entry_price matches a ladder level exactly, uses that index; otherwise uses the
        nearest valid interior level in the direction of entry.
        """
        if len(ladder) < 3:
            raise ValueError("Ladder must have at least 3 levels")

        # Exact or nearest match within interior [1, len-2]
        best_idx = 1
        best_diff = abs(ladder[1].price - entry_price)
        for idx in range(1, len(ladder) - 1):
            diff = abs(ladder[idx].price - entry_price)
            if diff < best_diff:
                best_diff = diff
                best_idx = idx
        return best_idx

    def process_price(
        self,
        live_price: Decimal,
        tick_timestamp: Optional[datetime] = None,
        tick_id: Optional[str] = None,
    ) -> List[LevelTransitionEvent]:
        """
        Processes a live market price update and returns any sequential level transition events.
        Idempotent when duplicate tick_id (or identical timestamp + price) arrives.
        """
        if self.state in (
            TradeLifecycleState.CLOSED_SL,
            TradeLifecycleState.CLOSED_FINAL_TARGET,
            TradeLifecycleState.CLOSED_TIME_EXIT,
            TradeLifecycleState.CLOSED_EMERGENCY,
            TradeLifecycleState.CANCELLED,
        ):
            return []

        price = Decimal(str(live_price))
        if price <= 0:
            raise ValueError(f"Invalid live price: {price}")

        ts = tick_timestamp or datetime.now(IST)
        dedup_key = tick_id or f"{ts.isoformat()}|{price}"
        if self._last_processed_tick_key == dedup_key:
            return []
        self._last_processed_tick_key = dedup_key

        events: List[LevelTransitionEvent] = []

        # 1. Check Stop-Loss FIRST (capital protection takes precedence)
        sl_hit = (
            price <= self.stop_loss_level.price
            if self.direction == TradeDirection.BUY
            else price >= self.stop_loss_level.price
        )
        if sl_hit:
            evt = LevelTransitionEvent(
                trade_id=self.trade_id,
                transition_seq=len(self.transitions) + 1,
                event_type="STOP_LOSS_HIT",
                trigger_price=price,
                previous_level_index=self.current_index,
                new_level_index=self.stop_loss_index,
                previous_level_price=self.current_level.price,
                new_level_price=self.stop_loss_level.price,
                old_stop_loss=self.stop_loss_level.price,
                new_stop_loss=self.stop_loss_level.price,
                old_target=self.target_level.price if self.target_level else None,
                new_target=None,
                timestamp=ts,
            )
            self.transitions.append(evt)
            self.state = TradeLifecycleState.CLOSED_SL
            events.append(evt)
            return events

        # 2. Sequential Target Progression — step ONE level at a time, NEVER skipping
        while self.target_index is not None:
            tgt_price = self.ladder[self.target_index].price
            target_reached = (
                price >= tgt_price
                if self.direction == TradeDirection.BUY
                else price <= tgt_price
            )
            if not target_reached:
                break

            old_curr_idx = self.current_index
            old_sl_idx = self.stop_loss_index
            achieved_idx = self.target_index

            # Advance strictly by 1 step
            new_curr_idx = achieved_idx
            new_sl_idx = old_curr_idx  # Previous level becomes new stop-loss

            # Guard: stop-loss must NEVER move backwards
            if self.direction == TradeDirection.BUY:
                assert new_sl_idx > old_sl_idx, "BUY stop-loss cannot move backwards"
                at_final = new_curr_idx >= self.final_target_index or new_curr_idx >= len(self.ladder) - 1
                next_tgt_idx = None if at_final else new_curr_idx + 1
            else:
                assert new_sl_idx < old_sl_idx, "SELL stop-loss cannot move backwards"
                at_final = new_curr_idx <= self.final_target_index or new_curr_idx <= 0
                next_tgt_idx = None if at_final else new_curr_idx - 1

            self.current_index = new_curr_idx
            self.stop_loss_index = new_sl_idx
            self.target_index = next_tgt_idx
            self._assert_invariants()

            event_type = "FINAL_TARGET_HIT" if at_final else "TARGET_ACHIEVED"
            evt = LevelTransitionEvent(
                trade_id=self.trade_id,
                transition_seq=len(self.transitions) + 1,
                event_type=event_type,
                trigger_price=price,
                previous_level_index=old_curr_idx,
                new_level_index=new_curr_idx,
                previous_level_price=self.ladder[old_curr_idx].price,
                new_level_price=self.ladder[new_curr_idx].price,
                old_stop_loss=self.ladder[old_sl_idx].price,
                new_stop_loss=self.ladder[new_sl_idx].price,
                old_target=tgt_price,
                new_target=self.ladder[next_tgt_idx].price if next_tgt_idx is not None else None,
                timestamp=ts,
            )
            self.transitions.append(evt)
            events.append(evt)

            if at_final:
                if self.final_target_rule == FinalTargetRule.EXIT_AT_FINAL_TARGET:
                    self.state = TradeLifecycleState.CLOSED_FINAL_TARGET
                else:
                    self.state = TradeLifecycleState.FINAL_TARGET_REACHED
                break
            else:
                self.state = TradeLifecycleState.TRAILING

        return events

    def to_state_dict(self) -> Dict[str, Any]:
        return {
            "trade_id": self.trade_id,
            "direction": self.direction.value,
            "initial_level_index": self.initial_level_index,
            "current_index": self.current_index,
            "stop_loss_index": self.stop_loss_index,
            "target_index": self.target_index,
            "final_target_index": self.final_target_index,
            "final_target_rule": self.final_target_rule.value,
            "state": self.state.value,
            "transition_count": self.transition_count,
            "current_level_price": str(self.current_level.price),
            "stop_loss_price": str(self.stop_loss_level.price),
            "target_price": str(self.target_level.price) if self.target_level else None,
            "final_target_price": str(self.final_target_level.price),
        }

    @classmethod
    def from_state_dict(
        cls,
        state_dict: Dict[str, Any],
        ladder: Sequence[LevelPoint],
    ) -> "SequentialLevelManager":
        mgr = cls(
            trade_id=state_dict["trade_id"],
            direction=TradeDirection(state_dict["direction"]),
            ladder=ladder,
            initial_level_index=int(state_dict["initial_level_index"]),
            final_target_rule=FinalTargetRule(state_dict["final_target_rule"]),
            final_target_index=int(state_dict["final_target_index"]),
        )
        mgr.current_index = int(state_dict["current_index"])
        mgr.stop_loss_index = int(state_dict["stop_loss_index"])
        mgr.target_index = (
            int(state_dict["target_index"]) if state_dict["target_index"] is not None else None
        )
        mgr.state = TradeLifecycleState(state_dict["state"])
        mgr._assert_invariants()
        return mgr
