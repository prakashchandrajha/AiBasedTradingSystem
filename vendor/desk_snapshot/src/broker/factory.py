from src.core.config import TRADING_MODE
from src.broker.broker_base import BrokerBase
from src.broker.paper_broker import PaperBroker
from src.broker.live_broker import LiveZerodhaBroker
import logging

logger = logging.getLogger("BrokerFactory")

class BrokerFactory:
    _instance = None
    
    @staticmethod
    def get_broker() -> BrokerBase:
        if BrokerFactory._instance is not None:
            return BrokerFactory._instance
            
        if TRADING_MODE == "LIVE":
            from src.core.preflight import check_pre_market_readiness

            preflight = check_pre_market_readiness()
            if not preflight.live_eligible:
                reason = "; ".join(preflight.reasons[:3]) or "pre-market readiness is not live-eligible"
                raise RuntimeError(
                    f"LIVE TRADING BLOCKED: pre-market readiness gate failed ({reason})"
                )
            logger.warning("🏭 BrokerFactory: Initializing LIVE Zerodha Broker (Real Capital).")
            BrokerFactory._instance = LiveZerodhaBroker()
        elif TRADING_MODE == "PAPER":
            logger.info("🏭 BrokerFactory: Initializing PAPER Broker Simulator.")
            BrokerFactory._instance = PaperBroker()
        else:
            raise ValueError(f"Unknown TRADING_MODE: {TRADING_MODE}")
            
        return BrokerFactory._instance
