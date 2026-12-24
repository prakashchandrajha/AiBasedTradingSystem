#!/usr/bin/env python3
"""Unit tests for execution/session_clock.py — the 09:16 → 15:35 session clock.

Pins the structural invariants: checkpoints come from the policy's own open,
cutoff and flat; they are ordered, unique and never place a trade.
"""
from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
EXECUTION_DIR = PROJECT_ROOT / "execution"
REPO_ROOT = PROJECT_ROOT.parent
for _p in (str(REPO_ROOT), str(PROJECT_ROOT), str(EXECUTION_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import execution.core.session_clock as sc


def _labels(cps):
    return [c.label for c in cps]


def test_checkpoints_are_ordered_unique_and_structural() -> None:
    cps = sc.session_checkpoints(
        open_hhmm=(9, 15), cutoff_hhmm=(14, 40), eod_hhmm=(15, 15), scan_every_min=30
    )
    minutes = [c.minutes for c in cps]
    assert minutes == sorted(minutes)
    assert len({(c.hhmm, c.label) for c in cps}) == len(cps)

    # 09:15 open -> 09:25 quarantine end. Nothing may fire before the open.
    assert min(minutes) >= 9 * 60 + 15
    first = cps[0]
    assert first.hhmm == "09:16" and first.label == "PRE_OPEN_CHECK"
    assert ("preflight", "prep") == first.command
    labels = _labels(cps)
    assert "OPENING_QUARANTINE_END" in labels
    assert cps[labels.index("OPENING_QUARANTINE_END")].hhmm == "09:25"

    by_label = {c.label: c for c in cps}
    assert by_label["ENTRY_CUTOFF"].hhmm == "14:40"
    assert by_label["EOD_FLAT"].hhmm == "15:15"
    assert by_label["POST_MARKET"].hhmm == "15:35"
    for label in ("ENTRY_CUTOFF", "PRE_FLAT_CHECK", "EOD_FLAT"):
        assert by_label[label].action_required, f"{label} must demand a human action"


def test_no_trading_command_is_ever_scheduled() -> None:
    cps = sc.session_checkpoints()
    forbidden = {"authorize_entry", "arm_trigger", "manage_position", "cancel_trigger", "exit"}
    for cp in cps:
        assert not (set(cp.command) & forbidden), f"{cp.label} schedules a trade action"


def test_expiry_day_flat_moves_with_the_policy() -> None:
    """An expiry-day flat must come from the policy's own eod time, not a
    hardcoded 15:15: the plan simply follows the earlier flat."""
    from execution.core.trading_policy import get_trading_policy

    policy = get_trading_policy()
    normal = sc.session_checkpoints(open_hhmm=(9, 15), cutoff_hhmm=policy.entry_cutoff, eod_hhmm=(15, 15))
    expiry = sc.session_checkpoints(open_hhmm=(9, 15), cutoff_hhmm=policy.entry_cutoff, eod_hhmm=(15, 0))
    normal_flat = {c.label: c for c in normal}["EOD_FLAT"]
    expiry_flat = {c.label: c for c in expiry}["EOD_FLAT"]
    assert normal_flat.hhmm == "15:15"
    assert expiry_flat.hhmm == "15:00"
    assert expiry_flat.minutes < normal_flat.minutes

    # The checkpoints built from the live policy agree with the policy's own flat.
    for cp in sc.plan_today(policy=policy):
        if cp.label == "EOD_FLAT":
            hh, mm = policy.get_eod_square_off()
            assert cp.hhmm == f"{hh:02d}:{mm:02d}"


def test_scan_cadence_is_bounded_by_cutoff() -> None:
    cps = sc.session_checkpoints(scan_every_min=5)
    cutoff = {c.label: c for c in cps}["ENTRY_CUTOFF"].minutes
    scans = [c for c in cps if c.label == "FLOW_SCAN"]
    assert scans, "a tight cadence must produce scans"
    assert all(c.minutes < cutoff for c in scans)
    gaps = [b.minutes - a.minutes for a, b in zip(scans, scans[1:])]
    assert set(gaps) == {5}
