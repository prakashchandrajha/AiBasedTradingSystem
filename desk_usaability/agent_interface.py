"""agent_interface.py — Clean Agent & IDE Interface for SmartTrading/desk.

Designed for AI Trading Agents (Antigravity, Codex, etc.) and algorithmic executors:
- Provides concise, prompt-ready intelligence summaries without cognitive clutter.
- Enforces strict collision mutex and friction hurdle verification before trade execution.
- Generates complete executable option setups with Black-76 Greeks, STT schedule, and dynamic ratchets.
- Can be invoked as a Python module or directly via CLI.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from desk_usaability.connector.desk_bridge import DeskBridge, ExecutionPlan, TradePermission


class AgentDeskInterface:
    """Unified interface designed specifically for AI Agents and automated decision engines."""

    def __init__(self) -> None:
        self.bridge = DeskBridge(auto_start=True)

    def get_agent_briefing(self) -> dict[str, Any]:
        """Returns a high-density, prompt-ready briefing of the live market state."""
        pulse = self.bridge.get_market_pulse()
        session = self.bridge.get_kite_session()
        macro = pulse["macro_tide"]
        nifty = macro.get("NIFTY", {})
        bnf = macro.get("BANKNIFTY", {})
        vix = macro.get("INDIA_VIX", {})

        return {
            "timestamp": pulse.get("timestamp"),
            "market_status": "LIVE" if pulse["is_market_live"] else "STANDBY / OFFLINE",
            "shm_age_sec": pulse["shm_age_sec"],
            "session_active": session["valid"],
            "indices": {
                "NIFTY": {
                    "spot": nifty.get("spot"),
                    "fut": nifty.get("fut"),
                    "basis": nifty.get("basis"),
                    "chg_pct": nifty.get("chg_pct"),
                    "dist_vwap_bps": nifty.get("vwap_bps"),
                    "fut_ofi_z": nifty.get("fut_ofi_z"),
                    "aggressor_imb_z": nifty.get("aggressor_imb_z"),
                    "velocity_persistence": nifty.get("velocity_persistence"),
                },
                "BANKNIFTY": {
                    "spot": bnf.get("spot"),
                    "chg_pct": bnf.get("chg_pct"),
                    "dist_vwap_bps": bnf.get("vwap_bps"),
                    "z_vecm_bnf": nifty.get("z_vecm_bnf"),
                },
                "INDIA_VIX": {
                    "ltp": vix.get("ltp"),
                    "chg_pct": vix.get("chg_pct"),
                },
            },
            "collision_guard": {
                "active_desk_positions_count": len(pulse["collision_symbols"]),
                "active_symbols": pulse["collision_symbols"],
            },
            "recent_scanner_bursts_count": len(pulse["recent_scanner_bursts"]),
            "scanner_bursts": pulse["recent_scanner_bursts"][:3],
        }

    def check_order(self, symbol: str, direction: str = "BUY") -> TradePermission:
        """Verifies if an AI trade order is safe to place without collision with desk."""
        return self.bridge.check_trade_permission(symbol, direction=direction)

    def build_option_plan(
        self,
        underlying: str,
        spot: float | None = None,
        strike_offset: int = 0,
        option_type: str = "CE",
        direction: str = "BUY",
        qty: int | None = None,
        atr: float = 30.0,
    ) -> ExecutionPlan | None:
        """Generates an end-to-end mathematically validated option execution plan."""
        current_spot = spot
        if current_spot is None or current_spot <= 0:
            pulse = self.bridge.get_market_pulse()
            u_upper = underlying.upper()
            if u_upper in ("NIFTY", "NIFTY 50"):
                current_spot = pulse["macro_tide"].get("NIFTY", {}).get("spot", 24000.0)
            elif u_upper in ("BANKNIFTY", "NIFTY BANK"):
                current_spot = pulse["macro_tide"].get("BANKNIFTY", {}).get("spot", 52000.0)
            else:
                current_spot = 24000.0

        return self.bridge.create_execution_plan(
            underlying=underlying,
            spot=current_spot,
            strike_offset_steps=strike_offset,
            option_type=option_type,
            direction=direction,
            qty=qty,
            atr=atr,
        )

    def close(self) -> None:
        self.bridge.stop()


def main() -> None:
    parser = argparse.ArgumentParser(description="AgentDeskInterface CLI")
    subparsers = parser.add_subparsers(dest="command")

    # Command: briefing
    subparsers.add_parser("briefing", help="Display full AI Agent briefing")

    # Command: pulse
    subparsers.add_parser("pulse", help="Display raw live market pulse")

    # Command: check
    check_p = subparsers.add_parser("check", help="Check trade permission against desk collision mutex")
    check_p.add_argument("--symbol", required=True, help="Contract symbol (e.g. NIFTY26DEC24000CE)")
    check_p.add_argument("--direction", default="BUY", choices=["BUY", "SELL"], help="Order direction")

    # Command: plan
    plan_p = subparsers.add_parser("plan", help="Build executable option trade plan")
    plan_p.add_argument("--underlying", default="NIFTY", help="Underlying asset (NIFTY, BANKNIFTY)")
    plan_p.add_argument("--spot", type=float, default=None, help="Spot price (optional, auto-read from SHM)")
    plan_p.add_argument("--offset", type=int, default=0, help="Strike step offset from ATM (0=ATM, 1=OTM1, -1=ITM1)")
    plan_p.add_argument("--type", default="CE", choices=["CE", "PE"], help="Option type")
    plan_p.add_argument("--direction", default="BUY", choices=["BUY", "SELL"], help="Direction")
    plan_p.add_argument("--qty", type=int, default=None, help="Quantity (defaults to 1 lot)")

    # Command: depth
    depth_p = subparsers.add_parser("depth", help="Inspect 5-level RAM depth for a symbol")
    depth_p.add_argument("--symbol", required=True, help="Symbol to inspect (e.g. 'NIFTY 50')")

    args = parser.parse_args()
    if not args.command:
        parser.print_help()
        sys.exit(0)

    agent_desk = AgentDeskInterface()
    try:
        if args.command == "briefing":
            briefing = agent_desk.get_agent_briefing()
            print(json.dumps(briefing, indent=2))
        elif args.command == "pulse":
            pulse = agent_desk.bridge.get_market_pulse()
            print(json.dumps(pulse, indent=2, default=str))
        elif args.command == "check":
            perm = agent_desk.check_order(args.symbol, direction=args.direction)
            print(json.dumps(perm.__dict__, indent=2))
        elif args.command == "plan":
            plan = agent_desk.build_option_plan(
                underlying=args.underlying,
                spot=args.spot,
                strike_offset=args.offset,
                option_type=args.type,
                direction=args.direction,
                qty=args.qty,
            )
            if plan:
                p_dict = {
                    "underlying": plan.underlying,
                    "tradingsymbol": plan.tradingsymbol,
                    "instrument_token": plan.instrument_token,
                    "strike": plan.strike,
                    "option_type": plan.option_type,
                    "lot_size": plan.lot_size,
                    "expiry": plan.expiry,
                    "entry_price": plan.entry_price,
                    "qty": plan.qty,
                    "direction": plan.direction,
                    "greeks": plan.greeks,
                    "friction": plan.friction.__dict__,
                    "executable_target": plan.executable_target,
                }
                print(json.dumps(p_dict, indent=2))
            else:
                print(json.dumps({"error": "Failed resolving option contract"}, indent=2))
        elif args.command == "depth":
            depth = agent_desk.bridge.get_l2_depth(args.symbol)
            print(json.dumps(depth, indent=2))
    finally:
        agent_desk.close()


if __name__ == "__main__":
    main()
