"""Test isolation for runtime files.

The decision journal is a live-session file. A test must never append its fake trades to
`ai-docs/journal/`; that is how test rows appeared in the real journal. Every test gets a
temporary journal directory instead.
"""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _isolate_decision_journal(tmp_path, monkeypatch):
    import execution.cockpit.session_context as session_context
    import execution.trade.paper_ledger as paper_ledger

    journal_dir = tmp_path / "journal"
    monkeypatch.setattr(paper_ledger, "JOURNAL_DIR", journal_dir)
    monkeypatch.setattr(session_context, "JOURNAL_DIR", journal_dir)
    yield journal_dir


@pytest.fixture(autouse=True, scope="module")
def _reclaim_cuda_between_modules():
    yield
    import gc

    gc.collect()
    try:
        import torch

        if torch.cuda.is_available():
            torch.cuda.synchronize()
            torch.cuda.empty_cache()
    except Exception:
        pass
