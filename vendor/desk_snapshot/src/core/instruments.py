"""
Instrument mapping and lookup.
Maps Kite instrument tokens to NSE symbols and vice versa.
"""
from typing import Optional, Dict

import datetime

class InstrumentCache:
    def __init__(self):
        self._token_to_symbol: Dict[int, str] = {}
        self._symbol_to_token: Dict[str, int] = {}
        self._raw_instruments = []
        
    def populate(self, instruments_list: list):
        """Populates the cache from the list of dictionaries returned by kite.instruments()"""
        self._raw_instruments = instruments_list
        for inst in instruments_list:
            if inst.get('exchange') in ['NSE', 'NFO', 'CDS', 'MCX']:
                token = inst['instrument_token']
                # Store full symbol with exchange prefix for safety if needed, 
                # but currently we map by tradingsymbol
                symbol = inst['tradingsymbol']
                self._token_to_symbol[token] = symbol
                self._symbol_to_token[symbol] = token

    def get_symbol(self, token: int) -> Optional[str]:
        return self._token_to_symbol.get(token)

    def get_token(self, symbol: str) -> Optional[int]:
        return self._symbol_to_token.get(symbol)
        
    def resolve_near_month(self, prefix: str, exchange: str) -> Optional[str]:
        """Finds the nearest expiry active future contract for a given prefix (e.g. USDINR, CRUDEOIL)."""
        import re
        now = datetime.datetime.now().date()
        valid_contracts = []
        for inst in self._raw_instruments:
            if inst.get('exchange') == exchange and inst.get('name') == prefix and inst.get('instrument_type') == 'FUT':
                symbol = inst.get('tradingsymbol', '')
                # For CDS currency futures, prefer liquid monthly contracts (e.g. USDINR26NOVFUT) over dead weeklies (e.g. USDINR26N06FUT)
                if exchange == 'CDS':
                    monthly_pattern = r'[0-9]{2}(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)FUT$'
                    if not re.search(monthly_pattern, symbol, re.IGNORECASE):
                        continue

                # Parse expiry date
                expiry_val = inst.get('expiry')
                if expiry_val:
                    try:
                        if isinstance(expiry_val, datetime.date):
                            expiry_date = expiry_val
                        else:
                            expiry_date = datetime.datetime.strptime(str(expiry_val), '%Y-%m-%d').date()
                        
                        if expiry_date >= now:
                            valid_contracts.append((expiry_date, symbol))
                    except (ValueError, TypeError):
                        expiry_date = None
        
        if valid_contracts:
            valid_contracts.sort(key=lambda x: x[0])
            return valid_contracts[0][1]
        return None

# Global singleton
_instrument_cache = InstrumentCache()

def populate_instruments(instruments_list: list):
    _instrument_cache.populate(instruments_list)

def get_symbol_for_token(token: int) -> Optional[str]:
    return _instrument_cache.get_symbol(token)

def get_token_for_symbol(symbol: str) -> Optional[int]:
    return _instrument_cache.get_token(symbol)

def resolve_near_month(prefix: str, exchange: str) -> Optional[str]:
    return _instrument_cache.resolve_near_month(prefix, exchange)
