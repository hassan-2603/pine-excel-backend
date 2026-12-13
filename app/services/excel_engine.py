from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


class ExcelSeriesType(str, Enum):
    """Exact series catalog extracted from daily levels.xlsx (Sheets 1-4) and Pine Script."""

    # Sheet1 Rows 1-3 (58 levels, 0.023 to 1.0) — exact match to Pine LVL (M=1)
    BNF_EXPIRY_STANDARD = "BNF_EXPIRY_STANDARD"

    # Sheet1 Rows 6-8 & Sheet2 Rows 19-21 (30 levels, 0.0023 to 0.05, includes 0.0161 & 0.0261)
    INDEX_SMALL = "INDEX_SMALL"

    # Sheet1 Rows 11-13 & Sheet4 Rows 11-13 (11 levels, 0.23 to 2.0)
    OPTION_PREMIUM_EXTENDED = "OPTION_PREMIUM_EXTENDED"

    # Sheet3 & Sheet4 option chains (6 levels, 0.23 to 1.0)
    OPTION_PREMIUM_CORE = "OPTION_PREMIUM_CORE"

    # Pine M1="OTHER" (LVL * 0.1) — 58 levels from 0.0023 to 0.100
    PINE_OTHER_0_1X = "PINE_OTHER_0_1X"

    # Pine M1="OPTION_SWING" (LVL * 10) — 58 levels from 0.23 to 10.0
    PINE_SWING_10X = "PINE_SWING_10X"


class ReferencePriceType(str, Enum):
    INDEX_PREV_CLOSE = "INDEX_PREV_CLOSE"
    OPTION_PREV_CLOSE = "OPTION_PREV_CLOSE"


# Exact 58 multipliers from Sheet1 Row 1 (D1:BI1) & Pine LVL array
BNF_EXPIRY_STANDARD_MULTIPLIERS: Tuple[Decimal, ...] = tuple(
    Decimal(x)
    for x in (
        "0.023", "0.038", "0.05", "0.061", "0.0786",
        "0.1", "0.123", "0.138", "0.15", "0.1786",
        "0.2", "0.223", "0.238", "0.25", "0.2786",
        "0.3", "0.323", "0.338", "0.35", "0.361",
        "0.3786", "0.4", "0.423", "0.438", "0.45",
        "0.461", "0.4786", "0.5", "0.523", "0.538",
        "0.55", "0.561", "0.5786", "0.6", "0.623",
        "0.638", "0.65", "0.661", "0.6786", "0.7",
        "0.723", "0.738", "0.75", "0.761", "0.7786",
        "0.8", "0.823", "0.838", "0.85", "0.861",
        "0.8786", "0.9", "0.923", "0.938", "0.95",
        "0.961", "0.986", "1",
    )
)

# Exact 30 multipliers from Sheet1 Row 6 (D6:AG6) & Sheet2 Row 19 (D19:AG19)
# Note: preserves 0.0161 and 0.0261 which are present in the workbook!
INDEX_SMALL_MULTIPLIERS: Tuple[Decimal, ...] = tuple(
    Decimal(x)
    for x in (
        "0.0023", "0.0038", "0.005", "0.0061", "0.00786",
        "0.01", "0.0123", "0.0138", "0.015", "0.0161",
        "0.01786", "0.02", "0.0223", "0.0238", "0.025",
        "0.0261", "0.02786", "0.03", "0.0323", "0.0338",
        "0.035", "0.0361", "0.03786", "0.04", "0.0423",
        "0.0438", "0.045", "0.0461", "0.04786", "0.05",
    )
)

# Exact 11 multipliers from Sheet1 Row 11 (D11:N11) & Sheet4 Row 11 (N11:X11)
OPTION_PREMIUM_EXTENDED_MULTIPLIERS: Tuple[Decimal, ...] = tuple(
    Decimal(x)
    for x in (
        "0.23", "0.38", "0.5", "0.61", "0.786",
        "1", "1.23", "1.38", "1.5", "1.786", "2",
    )
)

# Exact 6 multipliers from Sheet3 & Sheet4 option chains
OPTION_PREMIUM_CORE_MULTIPLIERS: Tuple[Decimal, ...] = tuple(
    Decimal(x)
    for x in ("0.23", "0.38", "0.5", "0.61", "0.786", "1")
)


def get_multipliers(series_type: ExcelSeriesType) -> Tuple[Decimal, ...]:
    if series_type == ExcelSeriesType.BNF_EXPIRY_STANDARD:
        return BNF_EXPIRY_STANDARD_MULTIPLIERS
    if series_type == ExcelSeriesType.INDEX_SMALL:
        return INDEX_SMALL_MULTIPLIERS
    if series_type == ExcelSeriesType.OPTION_PREMIUM_EXTENDED:
        return OPTION_PREMIUM_EXTENDED_MULTIPLIERS
    if series_type == ExcelSeriesType.OPTION_PREMIUM_CORE:
        return OPTION_PREMIUM_CORE_MULTIPLIERS
    if series_type == ExcelSeriesType.PINE_OTHER_0_1X:
        return tuple(m * Decimal("0.1") for m in BNF_EXPIRY_STANDARD_MULTIPLIERS)
    if series_type == ExcelSeriesType.PINE_SWING_10X:
        return tuple(m * Decimal("10") for m in BNF_EXPIRY_STANDARD_MULTIPLIERS)
    raise ValueError(f"Unknown ExcelSeriesType: {series_type}")


@dataclass(frozen=True)
class LevelPoint:
    """A single level in either the Negative (RL), Reference (ML), or Positive (PL) series."""

    series_type: ExcelSeriesType
    polarity: str  # "NEGATIVE", "REFERENCE", "POSITIVE"
    sequence_no: int  # 1-based within polarity (0 for REFERENCE)
    percentage: Decimal  # Raw Excel multiplier (e.g., Decimal("0.023"))
    price: Decimal
    label: str  # e.g., "RL-1 (2.3%)", "ML (0%)", "PL-1 (2.3%)"


@dataclass(frozen=True)
class GeneratedLevelSet:
    """Complete generated Positive & Negative level arrays plus unified tradeable ladder."""

    instrument: str
    reference_price_type: ReferencePriceType
    series_type: ExcelSeriesType
    trading_date: date
    reference_price_positive: Decimal
    reference_price_negative: Decimal
    generated_at: datetime
    negative_levels: Tuple[LevelPoint, ...]  # Ordered by ascending percentage (descending price)
    positive_levels: Tuple[LevelPoint, ...]  # Ordered by ascending percentage (ascending price)
    unified_ladder: Tuple[LevelPoint, ...]  # Strictly ascending price: [RL_last .. RL_1, ML, PL_1 .. PL_last]


class ExcelCalculationEngine:
    """
    Reproduces all four worksheets of daily levels.xlsx with exact Decimal arithmetic.
    Maintains isolated level arrays per (instrument, reference_price_type, series_type)
    so index levels and option premium levels are NEVER mixed and stale days are rejected.
    """

    def __init__(self) -> None:
        self._store: Dict[Tuple[str, ReferencePriceType, ExcelSeriesType], GeneratedLevelSet] = {}

    @staticmethod
    def calculate_negative(ref_price: Decimal, pct: Decimal) -> Decimal:
        """Exact Excel formula: =$C$row - ($C$row * pct)"""
        return ref_price - (ref_price * pct)

    @staticmethod
    def calculate_positive(ref_price: Decimal, pct: Decimal) -> Decimal:
        """Exact Excel formula: =($C$row * pct) + $C$row"""
        return (ref_price * pct) + ref_price

    def generate(
        self,
        instrument: str,
        reference_price: Decimal,
        series_type: ExcelSeriesType,
        reference_price_type: ReferencePriceType,
        trading_date: Optional[date] = None,
        negative_reference_price: Optional[Decimal] = None,
        filter_non_positive_for_ladder: bool = True,
    ) -> GeneratedLevelSet:
        ref_pos = Decimal(str(reference_price))
        ref_neg = Decimal(str(negative_reference_price)) if negative_reference_price is not None else ref_pos
        if ref_pos <= 0 or ref_neg <= 0:
            raise ValueError("Reference prices must be strictly positive")

        # Guard against mixing index & option series accidentally
        if reference_price_type == ReferencePriceType.INDEX_PREV_CLOSE and series_type in (
            ExcelSeriesType.OPTION_PREMIUM_CORE,
            ExcelSeriesType.OPTION_PREMIUM_EXTENDED,
        ):
            raise ValueError(
                f"Cannot apply option premium series {series_type.value} to INDEX_PREV_CLOSE"
            )

        t_date = trading_date or datetime.now(IST).date()
        multipliers = get_multipliers(series_type)

        neg_points: List[LevelPoint] = []
        pos_points: List[LevelPoint] = []

        for idx, pct in enumerate(multipliers, start=1):
            neg_price = self.calculate_negative(ref_neg, pct)
            pos_price = self.calculate_positive(ref_pos, pct)
            pct_display = f"{(pct * Decimal('100')).normalize():f}%"
            neg_points.append(
                LevelPoint(
                    series_type=series_type,
                    polarity="NEGATIVE",
                    sequence_no=idx,
                    percentage=pct,
                    price=neg_price,
                    label=f"RL-{idx} (-{pct_display})",
                )
            )
            pos_points.append(
                LevelPoint(
                    series_type=series_type,
                    polarity="POSITIVE",
                    sequence_no=idx,
                    percentage=pct,
                    price=pos_price,
                    label=f"PL-{idx} (+{pct_display})",
                )
            )

        # Build strictly ascending unified ladder: [RL_last .. RL_1, ML, PL_1 .. PL_last]
        ladder: List[LevelPoint] = []
        for pt in reversed(neg_points):
            if filter_non_positive_for_ladder and pt.price <= 0:
                continue
            ladder.append(pt)

        # Reference midpoint ML (only add single ML if ref_pos == ref_neg; otherwise use ref_pos as ML)
        ladder.append(
            LevelPoint(
                series_type=series_type,
                polarity="REFERENCE",
                sequence_no=0,
                percentage=Decimal("0"),
                price=ref_pos,
                label="ML (0%)",
            )
        )

        for pt in pos_points:
            if pt.price > ref_pos:
                ladder.append(pt)

        # Guarantee strict ascending order
        ladder.sort(key=lambda p: p.price)

        level_set = GeneratedLevelSet(
            instrument=instrument.upper().strip(),
            reference_price_type=reference_price_type,
            series_type=series_type,
            trading_date=t_date,
            reference_price_positive=ref_pos,
            reference_price_negative=ref_neg,
            generated_at=datetime.now(IST),
            negative_levels=tuple(neg_points),
            positive_levels=tuple(pos_points),
            unified_ladder=tuple(ladder),
        )

        key = (level_set.instrument, reference_price_type, series_type)
        self._store[key] = level_set
        return level_set

    def get_active_levels(
        self,
        instrument: str,
        reference_price_type: ReferencePriceType,
        series_type: ExcelSeriesType,
        expected_trading_date: Optional[date] = None,
    ) -> GeneratedLevelSet:
        key = (instrument.upper().strip(), reference_price_type, series_type)
        level_set = self._store.get(key)
        if level_set is None:
            raise KeyError(f"No levels generated for {key}")
        today = expected_trading_date or datetime.now(IST).date()
        if level_set.trading_date != today:
            raise ValueError(
                f"Stale levels detected for {instrument}: stored date {level_set.trading_date} != {today}"
            )
        return level_set

    def list_all(self) -> List[GeneratedLevelSet]:
        return list(self._store.values())
