"""Test configuration for the Capital Hopper suite.

`CapitalHopperCoordinator` refuses to construct unless
`AUTONOMOUS_CAPITAL_HOPPER_ENABLED=true`, because an autonomous entry path contradicts the
EXTERNAL_CIO_ONLY authority contract. Nothing in production sets that variable. This suite is the
one place that exercises the pipeline, so it opts in explicitly.

The test that proves the default-off behaviour deletes the variable itself, which overrides this.
"""
import pytest


@pytest.fixture(autouse=True)
def _enable_autonomous_capital_hopper(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUTONOMOUS_CAPITAL_HOPPER_ENABLED", "true")
