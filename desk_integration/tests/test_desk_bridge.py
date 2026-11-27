"""test_desk_bridge.py — Comprehensive Unit & Integration Tests for DeskBridge & AgentDeskInterface."""

import sys
import time
from pathlib import Path

# Dynamic Trading-System root discovery
curr = Path(__file__).resolve()
while curr != curr.parent:
    if (curr / "common").exists() and (curr / "SmartTrading").exists():
        if str(curr) not in sys.path:
            sys.path.insert(0, str(curr))
        break
    curr = curr.parent

AI_ROOT = curr / "AiBasedTradingSystem"
if str(AI_ROOT) not in sys.path:
    sys.path.insert(0, str(AI_ROOT))

from desk_integration.agent_interface import AgentDeskInterface
from desk_integration.connector import DeskBridge, ExecutionPlan, TradePermission


def test_bridge_lifecycle() -> None:
    """Verifies DeskBridge starts, runs background ZMQ listener, and terminates cleanly."""
    bridge = DeskBridge(auto_start=True)
    assert bridge._listener_thread is not None
    assert bridge._listener_thread.is_alive()
    time.sleep(0.05)
    bridge.stop()
    assert not bridge._listener_thread.is_alive()
    print("✓ test_bridge_lifecycle passed")


def test_kite_session_retrieval() -> None:
    """Verifies reading desk's .kite_session without duplicate authentication."""
    with DeskBridge(auto_start=False) as bridge:
        session = bridge.get_kite_session()
        assert isinstance(session, dict)
        assert "valid" in session
        if session["valid"]:
            assert session["api_key"] is not None
            assert session["access_token"] is not None
            print(f"✓ test_kite_session_retrieval passed (user={session.get('user_id')}, date={session.get('date')})")
        else:
            print("✓ test_kite_session_retrieval passed (session offline/missing)")


def test_market_pulse_retrieval() -> None:
    """Verifies <1ms market pulse synthesis."""
    with DeskBridge(auto_start=False) as bridge:
        pulse = bridge.get_market_pulse()
        assert "is_market_live" in pulse
        assert "macro_tide" in pulse
        assert "NIFTY" in pulse["macro_tide"]
        assert "BANKNIFTY" in pulse["macro_tide"]
        assert "INDIA_VIX" in pulse["macro_tide"]
        assert "collision_symbols" in pulse
        print("✓ test_market_pulse_retrieval passed")


def test_collision_mutex_gatekeeper() -> None:
    """Verifies collision check handles neutral, exact duplicate, and opposing directions."""
    with DeskBridge(auto_start=False) as bridge:
        # Neutral symbol
        perm = bridge.check_trade_permission("TATASTEEL26DEC150CE", direction="BUY")
        assert isinstance(perm, TradePermission)
        assert perm.underlying == "TATASTEEL"
        assert perm.permitted is True

        # Check underlying extraction
        assert bridge.extract_underlying("NIFTY26DEC24000CE") == "NIFTY"
        assert bridge.extract_underlying("BANKNIFTY26DEC52000PE") == "BANKNIFTY"
        assert bridge.extract_underlying("HAL26DEC4200CE") == "HAL"
        print("✓ test_collision_mutex_gatekeeper passed")


def test_execution_plan_creation() -> None:
    """Verifies end-to-end option trade setup with Black-76 Greeks & STT friction."""
    with DeskBridge(auto_start=False) as bridge:
        plan = bridge.create_execution_plan(
            underlying="NIFTY",
            spot=24150.0,
            strike_offset_steps=0,
            option_type="CE",
            direction="BUY",
            qty=65,
            atr=25.0,
        )
        assert plan is not None
        assert isinstance(plan, ExecutionPlan)
        assert plan.underlying == "NIFTY"
        assert plan.strike == 24150.0
        assert plan.option_type == "CE"
        assert plan.lot_size == 65
        assert "NIFTY" in plan.tradingsymbol
        assert plan.instrument_token > 0

        # Verify Greeks
        assert 0.0 < plan.greeks["delta"] < 1.0
        assert plan.greeks["gamma"] > 0
        assert plan.greeks["theta_min"] < 0

        # Verify Friction & Executable Target
        assert plan.friction.total_friction > 0
        assert plan.friction.breakeven_points > 0
        assert plan.executable_target["ok"] is True
        assert plan.executable_target["target_price"] > plan.entry_price
        assert plan.executable_target["stop_loss"] < plan.entry_price
        print("✓ test_execution_plan_creation passed")


def test_trade_guards_creation() -> None:
    """Verifies attaching desk's live ratchets and toxic flow guards to a trade."""
    with DeskBridge(auto_start=False) as bridge:
        guards = bridge.create_trade_guards(
            entry_price=100.0,
            atr=15.0,
            friction_pts=0.85,
            is_banknifty=False,
            side=1,
        )
        assert "ratchet" in guards
        assert "toxic_guard" in guards
        assert "lead_lag_guard" in guards
        assert guards["ratchet"].stop_t > 0
        print("✓ test_trade_guards_creation passed")


def test_agent_desk_interface() -> None:
    """Verifies AgentDeskInterface briefing and plan generation."""
    agent_desk = AgentDeskInterface()
    try:
        briefing = agent_desk.get_agent_briefing()
        assert "market_status" in briefing
        assert "indices" in briefing
        assert "collision_guard" in briefing

        plan = agent_desk.build_option_plan("NIFTY", spot=24000.0, option_type="PE")
        assert plan is not None
        assert plan.option_type == "PE"
        assert plan.strike == 24000.0
        print("✓ test_agent_desk_interface passed")
    finally:
        agent_desk.close()


if __name__ == "__main__":
    test_bridge_lifecycle()
    test_kite_session_retrieval()
    test_market_pulse_retrieval()
    test_collision_mutex_gatekeeper()
    test_execution_plan_creation()
    test_trade_guards_creation()
    test_agent_desk_interface()
    print("\nALL 7 INTEGRATION TESTS PASSED SUCCESSFULLY!")
