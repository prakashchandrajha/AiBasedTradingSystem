import os
import sys
import time
from pathlib import Path

# Add project root to sys.path
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

from src.scanner.scanner import SovereignScanner

if __name__ == "__main__":
    from src.core.singleton import acquire_singleton_lock
    acquire_singleton_lock("smart_trading_desk")
    
    scanner = SovereignScanner()
    scanner.start()
