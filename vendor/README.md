# vendor/desk_snapshot — frozen desk math

`SmartTrading/desk/src` is developed live (often with uncommitted edits). Our desk used to
import `src.math.*`, `src.scanner.*`, `src.microstructure.*` and `src.execution.ledger`
straight from that working tree, so a rename there killed us at import time.

This directory is a **frozen copy** of `SmartTrading/desk/src` plus `desk/config/application.yml`
(the `TRADING_MODE` source). `execution/desk_pin.py` imports `src.*` from here and takes the
live desk root back off `sys.path`.

- **Nothing here is edited by hand.** Edit the snapshot and the contract test fails on the
  tree hash.
- **SmartTrading is never written.** It stays read-only, and only for data files
  (`desk_pulse.json`, `frontier_policy.json`, `daily_regime.json`, `decision_journal/`,
  `by_date/`, `instruments.json`, `smart_trading.db` in `mode=ro`, `/dev/shm/.../ltp_cache.db`).
- The desk's own `.env` is **not** copied: `desk_pin` sets `_SMART_TRADING_NO_DOTENV=1` so
  their Kite API key/secret never lands in our process environment.

## Re-vendoring (deliberate, one commit)

Only after the desk's own tree is green:

```bash
cd /home/vvd/prakash/Trading-System/AiBasedTradingSystem
rsync -a --delete --exclude '__pycache__' --exclude '*.pyc' \
      /home/vvd/prakash/Trading-System/SmartTrading/desk/src vendor/desk_snapshot/
cp /home/vvd/prakash/Trading-System/SmartTrading/desk/config/application.yml vendor/desk_snapshot/config/
```

Then regenerate `vendor/VENDOR_STAMP.json` (source commit, dirty count, tree sha256), and run:

```bash
python3 -m pytest tests/test_desk_contract.py -q
python3 -m pytest tests stock_scanner/tests -q
./run_trader.sh selftest
```

If a vendored API changed shape, the contract test names the module and the missing attribute —
fix our call site, do not relax the pin.

## What this does not cover

Data files are still read from SmartTrading's live tree. They degrade softly (missing key →
neutral evidence, never a crash), but a renamed key is silent. `tests/test_desk_contract.py`
asserts the keys we depend on, so a rename fails the suite instead of zeroing OFI.
