# Archive

Modules moved here are unused. Nothing is deleted.

| File | Why it is here | Note |
|---|---|---|
| `mcude.py` | It was an alias bridge doing `from mcuda import *`. Every module (`execution/trader_cockpit.py`, `execution/ev_parity.py`, `claude_files/desk_calibrate.py`, `tests/test_ai_trader_system.py`) imports `mcuda` directly; no file imported `mcude`. | The real simulator is `mcuda.py`. Restore only if an external tool still asks for the old name. |
