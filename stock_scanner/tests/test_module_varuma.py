"""test_module_varuma.py — Test suite for Varuma Institutional Discovery Engine."""
from __future__ import annotations

import json
from pathlib import Path
import pytest
import sys

# Ensure AiBasedTradingSystem and modules are discoverable
AI_SYS = Path(__file__).resolve().parents[2]
if str(AI_SYS) not in sys.path:
    sys.path.insert(0, str(AI_SYS))

from modules.module_varuma import (
    VarumaEngine,
    VarumaCandidate,
    VarumaSelectionResult,
    format_varuma_report,
)


@pytest.fixture
def engine():
    return VarumaEngine(
        min_delivery_pct=50.0,
        min_delivery_val_cr=15.0,
        min_ato_val_cr=0.50,
        max_gap_pct=3.5,
        min_gap_pct=0.15,
    )


def test_compute_conviction_bullish_sweet_spot(engine):
    """High delivery, large turnover, positive ATO imbalance, sweet-spot gap up."""
    score, bias, state, reasons = engine.compute_conviction(
        delivery_pct=68.0,
        delivery_val_cr=250.0,
        gap_pct=1.2,
        ato_imbalance=0.65,
        ato_val_cr=2.5,
        macro_bias="CALL_BIAS",
        in_fno_ban=False,
    )
    assert score >= 0.50
    assert bias == "BULLISH_ACCUMULATION"
    assert state == "INSTITUTIONAL_LONG_BUILDUP"
    assert any("Institutional Delivery Accumulation" in r for r in reasons)
    assert any("Heavy ATO Buy Imbalance" in r for r in reasons)
    assert any("Coiled Sweet-Spot Gap Up" in r for r in reasons)


def test_compute_conviction_fno_ban_exclusion(engine):
    """Securities under F&O ban must be fail-closed and excluded."""
    score, bias, state, reasons = engine.compute_conviction(
        delivery_pct=85.0,
        delivery_val_cr=500.0,
        gap_pct=1.0,
        ato_imbalance=0.90,
        ato_val_cr=5.0,
        macro_bias="CALL_BIAS",
        in_fno_ban=True,
    )
    assert score == -1.0
    assert bias == "EXCLUDED_FNO_BAN"
    assert state == "EXCLUDED_FNO_BAN"
    assert any("F&O Ban" in r for r in reasons)


def test_compute_conviction_exhaustion_gap_penalty(engine):
    """A runaway gap > 3.5% should be penalized as an exhaustion gap."""
    score_normal, _, _, _ = engine.compute_conviction(
        delivery_pct=60.0,
        delivery_val_cr=150.0,
        gap_pct=1.0,
        ato_imbalance=0.20,
        ato_val_cr=1.5,
        macro_bias="NEUTRAL",
        in_fno_ban=False,
    )
    score_exhaustion, _, state, reasons = engine.compute_conviction(
        delivery_pct=60.0,
        delivery_val_cr=150.0,
        gap_pct=4.8,  # Excessive gap
        ato_imbalance=0.20,
        ato_val_cr=1.5,
        macro_bias="NEUTRAL",
        in_fno_ban=False,
    )
    assert score_exhaustion < score_normal
    assert state == "EXHAUSTION_BREAKOUT"
    assert any("Overextended Exhaustion Gap" in r for r in reasons)


def test_compute_conviction_bearish_distribution(engine):
    """Low delivery, negative ATO imbalance, and down gap."""
    score, bias, state, reasons = engine.compute_conviction(
        delivery_pct=25.0,
        delivery_val_cr=80.0,
        gap_pct=-1.5,
        ato_imbalance=-0.75,
        ato_val_cr=2.0,
        macro_bias="PUT_BIAS",
        in_fno_ban=False,
    )
    assert score <= -0.25
    assert bias == "BEARISH_DISTRIBUTION"
    assert state == "INSTITUTIONAL_SHORT_BUILDUP"
    assert any("Heavy ATO Sell Overhang" in r for r in reasons)


def test_compute_conviction_sub_institutional_ato_dampening(engine):
    """Tiny ATO order values (e.g. ₹0.15 Cr) should be dampened as retail noise."""
    score_large, _, _, _ = engine.compute_conviction(
        delivery_pct=60.0,
        delivery_val_cr=100.0,
        gap_pct=1.0,
        ato_imbalance=0.80,
        ato_val_cr=3.0,  # Institutional
        macro_bias="CALL_BIAS",
        in_fno_ban=False,
    )
    score_tiny, _, _, reasons = engine.compute_conviction(
        delivery_pct=60.0,
        delivery_val_cr=100.0,
        gap_pct=1.0,
        ato_imbalance=0.80,
        ato_val_cr=0.15,  # Sub-institutional (15 Lakhs)
        macro_bias="CALL_BIAS",
        in_fno_ban=False,
    )
    assert score_tiny < score_large
    assert any("Sub-Institutional ATO Volume" in r for r in reasons)


def test_scan_real_market_date(engine):
    """Verify scan against canonical 2026-11-27 Desk premarket files."""
    result = engine.scan(target_date="2026-11-27", top_n=5)
    assert isinstance(result, VarumaSelectionResult)
    assert result.trading_date == "2026-11-27"
    assert result.total_scanned > 0
    # Under BEARISH_LIQUIDATION, PE candidates should be heavily populated
    assert len(result.bearish_hopper_pool) > 0
    assert "INFY" in result.bearish_hopper_pool or "TCS" in result.bearish_hopper_pool
    # Confirm banned symbols are not in active hopper pool
    assert "APLAPOLLO" not in result.bullish_hopper_pool
    assert "MANAPPURAM" not in result.bullish_hopper_pool


def test_get_autonomous_hopper_spec(engine):
    """Verify autonomous CIO specification correctly aligns with Macro Tide."""
    spec = engine.get_autonomous_hopper_spec(target_date="2026-11-27", pool_size=5)
    assert spec["trading_date"] == "2026-11-27"
    assert spec["macro_regime"] == "BEARISH_LIQUIDATION"
    assert spec["primary_direction"] == "PE"
    assert len(spec["primary_hopper_pool"]) > 0
    assert "INFY" in spec["primary_hopper_pool"] or "AXISBANK" in spec["primary_hopper_pool"]
    assert "thesis" in spec


def test_missing_files_graceful_failover():
    """Engine must fail gracefully without crashing when target date files do not exist."""
    dummy_engine = VarumaEngine(
        data_roots=[Path("/tmp/non_existent_path")],
        ai_runtime_dir=Path("/tmp/non_existent_ai"),
    )
    result = dummy_engine.scan(target_date="1999-01-01", top_n=5)
    assert result.total_scanned == 0
    assert result.total_qualified == 0
    assert result.bullish_hopper_pool == []
    assert result.bearish_hopper_pool == []


def test_format_varuma_report(engine):
    """Verify markdown report generation."""
    result = engine.scan(target_date="2026-11-27", top_n=3)
    report = format_varuma_report(result)
    assert "### Varuma Institutional Selection Intelligence" in report
    assert "Top PE Breakdown Hopper Pool" in report
    assert "| Symbol | Bias | Buildup State | Score |" in report


def test_earnings_blackout_veto(engine):
    """Verify T=0 Earnings Day results in an instant EVENT_BLACKOUT veto."""
    score, bias, state, reasons = engine.compute_conviction(
        delivery_pct=65.0,
        delivery_val_cr=120.0,
        gap_pct=1.2,
        ato_imbalance=0.45,
        ato_val_cr=3.5,
        macro_bias="CALL_BIAS",
        in_fno_ban=False,
        is_earnings_day=True,
    )
    assert score == 0.0
    assert bias == "EXCLUDED_EARNINGS"
    assert state == "EVENT_BLACKOUT"
    assert any("Earnings Event Day (T=0) Veto" in r for r in reasons)


def test_earnings_blacklist_in_scan(engine):
    """Verify blacklisted earnings symbols are excluded from active hopper pools."""
    engine.today_event_blacklist.add("INFY")
    result = engine.scan(target_date="2026-11-27", top_n=5)
    # INFY must not be in primary or secondary active hopper pools
    assert "INFY" not in result.bullish_hopper_pool
    assert "INFY" not in result.bearish_hopper_pool
    # But it should be present in raw candidates tagged as EVENT_BLACKOUT
    infy_cand = [c for c in result.candidates if c.symbol == "INFY"]
    if infy_cand:
        assert infy_cand[0].fno_buildup_state == "EVENT_BLACKOUT"
    engine.today_event_blacklist.clear()

