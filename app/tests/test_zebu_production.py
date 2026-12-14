from datetime import datetime, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from app.services.order_manager import slice_quantity_for_freeze
from app.services.zebu_auth import next_0600_ist_utc
from app.services.zebu_market_data import QuoteStateCache
from app.services.zebu_orders import round_to_tick

IST = ZoneInfo("Asia/Kolkata")


def test_next_0600_ist_expiry_calculation():
    # Before 06:00 IST -> expires same day 06:00 IST (00:30 UTC)
    before = datetime(2026, 12, 14, 5, 15, tzinfo=IST).astimezone(timezone.utc)
    exp1 = next_0600_ist_utc(before)
    assert exp1.astimezone(IST).hour == 6
    assert exp1.astimezone(IST).day == 14

    # After 06:00 IST -> expires next day 06:00 IST
    after = datetime(2026, 12, 14, 9, 15, tzinfo=IST).astimezone(timezone.utc)
    exp2 = next_0600_ist_utc(after)
    assert exp2.astimezone(IST).hour == 6
    assert exp2.astimezone(IST).day == 15


def test_quote_state_cache_delta_merge_and_poi_protection():
    cache = QuoteStateCache(stale_seconds=15)
    # Initial touchline packet with full fields
    cache.merge_packet("NFO", "12345", "NIFTY19MAY26C24900", {"lp": "150.5", "o": "140", "c": "135", "oi": "50000", "poi": "48000"})
    # Incremental delta packet missing o/c and sending poi=0 (must NOT overwrite o/c or poi!)
    st = cache.merge_packet("NFO", "12345", "NIFTY19MAY26C24900", {"lp": "152.25", "poi": "0", "bp1": "152.10"})
    assert st.lp == Decimal("152.25")
    assert st.o == Decimal("140")
    assert st.c == Decimal("135")
    assert st.poi == 48000
    assert st.bp1 == Decimal("152.10")


def test_freeze_quantity_slicing_and_tick_rounding():
    # NIFTY lot=65, freeze=1800 -> max slice = (1800 // 65) * 65 = 1755
    slices = slice_quantity_for_freeze(quantity=3900, lot_size=65, freeze_limit=1800)
    assert slices == [1755, 1755, 390]
    assert sum(slices) == 3900
    assert all(s % 65 == 0 for s in slices)

    assert round_to_tick(Decimal("152.23"), Decimal("0.05")) == Decimal("152.25")
    assert round_to_tick(Decimal("152.22"), Decimal("0.05")) == Decimal("152.20")
