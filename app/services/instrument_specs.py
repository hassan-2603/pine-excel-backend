from dataclasses import dataclass
from decimal import Decimal
from typing import Dict, Optional


@dataclass(frozen=True)
class InstrumentSpec:
    symbol: str
    exchange_segment: str
    strike_spread: int
    lot_size: int
    index_exchange: str = "NSE"
    index_token: str = ""


# Exact specifications preserved from GAURAV_SIR_EXCEL_MODIFICATION_005 Pine Script
INSTRUMENT_SPECS: Dict[str, InstrumentSpec] = {
    "BANKNIFTY": InstrumentSpec(
        symbol="BANKNIFTY",
        exchange_segment="NFO",
        strike_spread=100,
        lot_size=30,
        index_exchange="NSE",
        index_token="26009",
    ),
    "NIFTY": InstrumentSpec(
        symbol="NIFTY",
        exchange_segment="NFO",
        strike_spread=50,
        lot_size=65,
        index_exchange="NSE",
        index_token="26000",
    ),
    "SENSEX": InstrumentSpec(
        symbol="SENSEX",
        exchange_segment="BFO",
        strike_spread=100,
        lot_size=20,
        index_exchange="BSE",
        index_token="1",
    ),
    "MIDCPNIFTY": InstrumentSpec(
        symbol="MIDCPNIFTY",
        exchange_segment="NFO",
        strike_spread=50,
        lot_size=30,
        index_exchange="NSE",
        index_token="26074",
    ),
    "CRUDEOIL": InstrumentSpec(
        symbol="CRUDEOIL",
        exchange_segment="MCX",
        strike_spread=50,
        lot_size=100,
        index_exchange="MCX",
        index_token="",
    ),
    "NATURALGAS": InstrumentSpec(
        symbol="NATURALGAS",
        exchange_segment="MCX",
        strike_spread=5,
        lot_size=1250,
        index_exchange="MCX",
        index_token="",
    ),
}

MONTH_TO_NUM = {
    "JAN": "1", "FEB": "2", "MAR": "3", "APR": "4",
    "MAY": "5", "JUN": "6", "JUL": "7", "AUG": "8",
    "SEP": "9", "OCT": "10", "NOV": "11", "DEC": "12",
}


def resolve_instrument_spec(raw_symbol: str) -> InstrumentSpec:
    upper = raw_symbol.upper().strip()
    if upper.startswith("BANKNIFTY"):
        return INSTRUMENT_SPECS["BANKNIFTY"]
    if upper.startswith("NIFTY"):
        return INSTRUMENT_SPECS["NIFTY"]
    if upper.startswith("BSX") or upper.startswith("SENSEX"):
        return INSTRUMENT_SPECS["SENSEX"]
    if upper.startswith("MIDCPNIFTY"):
        return INSTRUMENT_SPECS["MIDCPNIFTY"]
    if upper.startswith("CRUDEOIL"):
        return INSTRUMENT_SPECS["CRUDEOIL"]
    if upper.startswith("NATURALGAS"):
        return INSTRUMENT_SPECS["NATURALGAS"]
    raise ValueError(f"Unsupported instrument: {raw_symbol}")


def calculate_option_strike(
    spot_price: Decimal,
    strike_spread: int,
    strike_dist: int,
    direction: str,
) -> int:
    """
    Exact Pine Script strike rounding logic:
        modulo = close % strike_spr
        strike_excess = -modulo if modulo < strike_spr / 2 else strike_spr - modulo
        BUY  -> call_strike = (close + strike_excess) + (strike_spr * strike_dist)
        SELL -> put_strike  = (close + strike_excess) - (strike_spr * strike_dist)
    """
    spr = Decimal(strike_spread)
    modulo = spot_price % spr
    if modulo < (spr / Decimal("2")):
        strike_excess = -modulo
    else:
        strike_excess = spr - modulo

    atm = spot_price + strike_excess
    if direction.upper() == "BUY":
        strike = atm + (spr * Decimal(strike_dist))
    elif direction.upper() == "SELL":
        strike = atm - (spr * Decimal(strike_dist))
    else:
        raise ValueError(f"Invalid direction: {direction}")
    return int(strike)


def build_zebu_option_symbol(
    instrument: str,
    expiry_day: str,
    expiry_month: str,
    expiry_year_2d: str,
    option_type: str,  # "C" or "P"
    strike: int,
    chart_mode: str = "INDEX_KA_CHART",
) -> str:
    """
    Reproduces Pine Script SYM(A, B) trading symbol format for Zebu MYNT/NorenOMS.
    - NIFTY/BANKNIFTY/CRUDEOIL/NATURALGAS/MIDCPNIFTY: <SYM><DD><MMM><YY><C|P><STRIKE>
    - SENSEX weekly: SENSEX<YY><M><DD><STRIKE><CE|PE>
    - SENSEX monthly: SENSEX<YY><MMM><STRIKE><CE|PE>
    """
    spec = resolve_instrument_spec(instrument)
    sym = spec.symbol
    o_d = expiry_day.zfill(2)
    o_m = expiry_month.upper().strip()
    dy = expiry_year_2d.zfill(2)[-2:]
    opt_c_or_p = "C" if option_type.upper().startswith("C") else "P"
    opt_ce_or_pe = "CE" if opt_c_or_p == "C" else "PE"

    if sym == "SENSEX":
        if chart_mode in ("SENSEX_WEEKLY_INDEX", "SENSEX_WEEKLY_DIRECT"):
            m_num = MONTH_TO_NUM.get(o_m, o_m)
            return f"{sym}{dy}{m_num}{o_d}{strike}{opt_ce_or_pe}"
        return f"{sym}{dy}{o_m}{strike}{opt_ce_or_pe}"

    return f"{sym}{o_d}{o_m}{dy}{opt_c_or_p}{strike}"
