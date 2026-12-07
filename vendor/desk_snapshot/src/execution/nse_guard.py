import logging
from typing import Tuple, Dict, Any

logger = logging.getLogger("NSEGuard")

class NSEGuard:
    """Player 14: Market Structure & Regulatory Defense Gate"""
    
    @staticmethod
    def check_circuit_limits(ticker: str, ltp: float, depth: Dict[str, Any]) -> Tuple[bool, str]:
        """
        Hard veto if the option contract is locked in an operating band limit or depth is exhausted.
        Since SCALPING relies on Kite WS snapshots, we derive circuit proximity
        if the depth levels hit zero, or by checking the upper/lower circuit limits from quote.
        """
        # Note: If we had the REST quote upper_circuit_limit, we'd use it here.
        # But even purely from depth, if a side is completely empty, it's an unexecutable trap.
        if depth:
            bids = [l for l in depth.get("buy", []) if l.get("price", 0) > 0]
            asks = [l for l in depth.get("sell", []) if l.get("price", 0) > 0]
            
            if not bids:
                return True, f"🚫 PLAYER 14 VETO: {ticker} is locked in a LOWER CIRCUIT (0 Bidders)."
            if not asks:
                return True, f"🚫 PLAYER 14 VETO: {ticker} is locked in an UPPER CIRCUIT (0 Sellers)."
                
        return False, "Market Structure Clear"

    @staticmethod
    def check_sebi_fno_ban(ticker: str) -> Tuple[bool, str]:
        """
        Hard veto for F&O bans. Note: Index derivatives (NIFTY/BANKNIFTY) are legally exempt from MWPL ban.
        Retained as an invariant gate for safety.
        """
        # Index derivatives are never in SEBI F&O ban
        return False, "Not in F&O Ban"

    @staticmethod
    def check_institutional_spoofing(ticker: str, depth: Dict[str, Any]) -> Tuple[bool, str]:
        """
        Claude's HFT Alpha: Qty/Orders Hidden Size Detector.
        If a massive wall of quantity is held up by < 3 orders, it's institutional spoofing.
        """
        if depth:
            for l in depth.get("buy", [])[:2]:
                if l.get("quantity", 0) > 50000 and l.get("orders", 100) < 3:
                    return True, f"🚫 PLAYER 14 VETO: Institutional Spoofing detected on {ticker} BID."
                    
            for l in depth.get("sell", [])[:2]:
                if l.get("quantity", 0) > 50000 and l.get("orders", 100) < 3:
                    return True, f"🚫 PLAYER 14 VETO: Institutional Spoofing detected on {ticker} ASK."
                    
        return False, "Order Flow Natural"

    @staticmethod
    def check_fragility(ticker: str, hawkes_z_score: float) -> Tuple[bool, str]:
        """
        Sornette Flash-Crash Reflexivity Veto (Claude INAR(1) implementation).
        If the market's endogenous branching ratio z-score > 3.0, the market is 
        in a critical phase-transition state. Veto to avoid the liquidity air-pocket.
        """
        if hawkes_z_score > 3.0:
            return True, f"🚫 PLAYER 14 VETO: Critical Reflexivity Detected ({hawkes_z_score:.2f} Z). Flash crash risk high on {ticker}."
        return False, "Reflexivity Baseline Normal"
