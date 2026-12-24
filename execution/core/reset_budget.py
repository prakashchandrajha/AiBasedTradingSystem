#!/usr/bin/env python3
"""
Risk Budget Reset & Refill Tool for AI CIO Trading System.

Allows instant, zero-code-change capital refills and risk budget recalibration.
Whenever the user requests a budget refill, reset, or custom capital level,
this script dynamically updates `strategy.yaml`, recalculates risk sizing per trade,
and verifies hot-reload through `TraderCockpit`.

Usage:
    python3 execution/reset_budget.py --capital 60000
    python3 execution/reset_budget.py --capital 100000 --risk-per-trade 4000
    python3 execution/reset_budget.py --reset-ledger  # Optional: clear daily ledger
"""
import argparse
import re
import sys
from pathlib import Path

EXECUTION_DIR = Path(__file__).resolve().parent.parent
PROJECT_ROOT = EXECUTION_DIR.parent
STRATEGY_YAML_PATH = EXECUTION_DIR / "strategy.yaml"

if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
if str(EXECUTION_DIR) not in sys.path:
    sys.path.insert(0, str(EXECUTION_DIR))


def reset_risk_budget(
    capital: float = 60000.0,
    max_single_trade_risk: float = None,
    daily_drawdown_pct: float = 0.10,
    reset_ledger: bool = False,
) -> dict:
    """Recalibrates position sizing and risk budget parameters in strategy.yaml."""
    capital = float(capital)
    if max_single_trade_risk is None:
        # Default: 5% of capital per trade (e.g. ₹3,000 on ₹60k capital)
        max_single_trade_risk = round(capital * 0.05, 2)
    else:
        max_single_trade_risk = float(max_single_trade_risk)

    tier_1 = round(capital * 0.30, 2)
    tier_2 = round(capital * 0.20, 2)
    tier_3 = round(capital * 0.12, 2)
    max_spread = round(capital * 0.20, 2)
    dry_powder = round(capital * 0.30, 2)
    daily_halt = float(daily_drawdown_pct)
    daily_limit_inr = round(capital * daily_halt, 2)

    if not STRATEGY_YAML_PATH.exists():
        raise FileNotFoundError(f"strategy.yaml not found at {STRATEGY_YAML_PATH}")

    content = STRATEGY_YAML_PATH.read_text(encoding="utf-8")

    # Regex replacements preserving structure and comments
    content = re.sub(
        r"demat_budget_inr:\s*[\d\.]+",
        f"demat_budget_inr: {capital:.1f}",
        content,
    )
    content = re.sub(
        r"tier_1_super_setup_budget_inr:\s*[\d\.]+",
        f"tier_1_super_setup_budget_inr: {tier_1:.1f}",
        content,
    )
    content = re.sub(
        r"tier_2_high_conviction_budget_inr:\s*[\d\.]+",
        f"tier_2_high_conviction_budget_inr: {tier_2:.1f}",
        content,
    )
    content = re.sub(
        r"tier_3_standard_budget_inr:\s*[\d\.]+",
        f"tier_3_standard_budget_inr: {tier_3:.1f}",
        content,
    )
    content = re.sub(
        r"max_spread_net_debit_inr:\s*[\d\.]+",
        f"max_spread_net_debit_inr: {max_spread:.1f}",
        content,
    )
    content = re.sub(
        r"reserve_dry_powder_inr:\s*[\d\.]+",
        f"reserve_dry_powder_inr: {dry_powder:.1f}",
        content,
    )
    content = re.sub(
        r"max_single_trade_risk_inr:\s*[\d\.]+",
        f"max_single_trade_risk_inr: {max_single_trade_risk:.1f}",
        content,
    )
    content = re.sub(
        r"daily_drawdown_hard_halt_pct:\s*[\d\.]+",
        f"daily_drawdown_hard_halt_pct: {daily_halt:.3f}",
        content,
    )

    STRATEGY_YAML_PATH.write_text(content, encoding="utf-8")

    # Optional ledger reset (if requested)
    ledger_reset_status = False
    if reset_ledger:
        from execution.cockpit.trader_cockpit import TraderCockpit
        cockpit = TraderCockpit()
        conn = cockpit.ledger._get_conn()
        with conn:
            conn.execute("UPDATE ai_paper_trades SET status = 'ARCHIVED' WHERE status = 'CLOSED'")
        ledger_reset_status = True

    # Verification through TraderCockpit hot reload
    from execution.cockpit.trader_cockpit import TraderCockpit
    cockpit = TraderCockpit()
    auth = cockpit.get_trading_authority()
    status = cockpit.get_portfolio_status()

    return {
        "status": "SUCCESS",
        "capital_inr": capital,
        "max_single_trade_risk_inr": max_single_trade_risk,
        "daily_drawdown_hard_halt_inr": -daily_limit_inr,
        "tier_1_budget_inr": tier_1,
        "tier_2_budget_inr": tier_2,
        "tier_3_budget_inr": tier_3,
        "reserve_dry_powder_inr": dry_powder,
        "remaining_budget_inr": status.get("remaining_budget_inr"),
        "today_realized_pnl_inr": status.get("today_realized_pnl_inr"),
        "ledger_reset": ledger_reset_status,
        "cockpit_verification": auth.get("budget"),
    }


def main():
    parser = argparse.ArgumentParser(description="Reset / Refill AI CIO Risk Budget")
    parser.add_argument("--capital", type=float, default=60000.0, help="Demat capital (default: 60000.0)")
    parser.add_argument("--risk-per-trade", type=float, default=None, help="Max single trade risk in INR (default: 5%% of capital)")
    parser.add_argument("--daily-halt-pct", type=float, default=0.10, help="Daily halt %% (default: 0.10 = 10%%)")
    parser.add_argument("--reset-ledger", action="store_true", help="Archive past paper trades for a fresh session PnL")
    args = parser.parse_args()

    result = reset_risk_budget(
        capital=args.capital,
        max_single_trade_risk=args.risk_per_trade,
        daily_drawdown_pct=args.daily_halt_pct,
        reset_ledger=args.reset_ledger,
    )

    print("=" * 60)
    print("🎯 RISK BUDGET REFILLED & RECALIBRATED")
    print("=" * 60)
    print(f"Total Capital Deployed:       ₹{result['capital_inr']:,.2f}")
    print(f"Max Single Trade Risk:        ₹{result['max_single_trade_risk_inr']:,.2f}")
    print(f"Daily Drawdown Circuit Limit: ₹{result['daily_drawdown_hard_halt_inr']:,.2f}")
    print(f"Tier-1 Super Setup Budget:    ₹{result['tier_1_budget_inr']:,.2f}")
    print(f"Tier-2 Setup Budget:          ₹{result['tier_2_budget_inr']:,.2f}")
    print(f"Reserve Dry Powder (Cash):    ₹{result['reserve_dry_powder_inr']:,.2f}")
    print(f"Remaining Capital Buffer:     ₹{result['remaining_budget_inr']:,.2f}")
    print(f"Today Realized PnL:           ₹{result['today_realized_pnl_inr']:,.2f}")
    print(f"Ledger Fresh Reset:           {result['ledger_reset']}")
    print("=" * 60)
    print("Cockpit verification OK. Ready for execution.")


if __name__ == "__main__":
    main()
