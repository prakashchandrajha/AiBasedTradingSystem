#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUNTIME_DIR="$ROOT_DIR/execution/runtime"
PID_FILE="$RUNTIME_DIR/guardian.pid"
LOG_FILE="$RUNTIME_DIR/guardian.log"
PYTHON_BIN="${PYTHON_BIN:-/usr/bin/python3}"

mkdir -p "$RUNTIME_DIR"
export PYTHONPATH="$ROOT_DIR/..:$ROOT_DIR:$ROOT_DIR/execution:${PYTHONPATH:-}"

cmd="${1:-status}"
if [[ $# -gt 0 ]]; then
  shift
fi

is_running() {
  if [[ -f "$PID_FILE" ]]; then
    local pid
    pid="$(cat "$PID_FILE" 2>/dev/null || true)"
    if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
      return 0
    fi
  fi
  return 1
}

case "$cmd" in
  start)
    if is_running; then
      echo "Guardian already running (PID $(cat "$PID_FILE"))."
      exit 0
    fi
    nohup "$PYTHON_BIN" -u "$ROOT_DIR/execution/guardian.py" ${1+"$@"} > "$LOG_FILE" 2>&1 &
    pid=$!
    echo "$pid" > "$PID_FILE"
    sleep 1
    if kill -0 "$pid" 2>/dev/null; then
      echo "Guardian started (PID $pid) | Log: $LOG_FILE"
    else
      echo "Guardian failed to start. Check $LOG_FILE"
      exit 1
    fi
    ;;

  watchdog)
    exec "$PYTHON_BIN" "$ROOT_DIR/execution/guardian.py" --watchdog ${1+"$@"}
    ;;

  stop)
    if is_running; then
      pid="$(cat "$PID_FILE")"
      kill "$pid" 2>/dev/null || true
      rm -f "$PID_FILE"
      echo "Guardian stopped (PID $pid)."
    else
      rm -f "$PID_FILE"
      echo "Guardian is not running."
    fi
    ;;

  status)
    if is_running; then
      echo "Guardian: RUNNING (PID $(cat "$PID_FILE"))"
    else
      echo "Guardian: STOPPED"
    fi
    "$PYTHON_BIN" - <<'PY'
import json
from pathlib import Path
from execution.screener_bridge import is_bridge_running
from execution.trader_cockpit import get_cockpit

print("Screener Bridge (:8776):", json.dumps(is_bridge_running()))
hb = Path("execution/runtime/guardian_heartbeat.json")
if hb.exists():
    print("Heartbeat:", hb.read_text().strip())
c = get_cockpit()
print("Authority:", json.dumps(c.get_trading_authority(), indent=2, default=str))
PY
    ;;

  briefing)
    "$PYTHON_BIN" -c 'from execution.trader_cockpit import get_cockpit; print(get_cockpit().build_briefing(force_refresh=True)["formatted_text"])'
    ;;

  prep)
    "$PYTHON_BIN" -c 'from execution.trader_cockpit import get_cockpit; print(get_cockpit().build_morning_prep(force_refresh_nse=True)["formatted_text"])'
    ;;

  preflight)
    "$PYTHON_BIN" "$ROOT_DIR/execution/cio_helper.py" preflight ${1+"$@"}
    ;;

  pulse)
    "$PYTHON_BIN" "$ROOT_DIR/execution/cio_helper.py" pulse ${1+"$@"}
    ;;

  radar)
    "$PYTHON_BIN" "$ROOT_DIR/execution/cio_helper.py" radar ${1+"$@"}
    ;;

  sl-audit)
    "$PYTHON_BIN" "$ROOT_DIR/execution/cio_helper.py" sl-audit ${1+"$@"}
    ;;

  eod-review)
    "$PYTHON_BIN" "$ROOT_DIR/execution/cio_helper.py" eod-review ${1+"$@"}
    ;;

  screener-server)
    exec "$PYTHON_BIN" "$ROOT_DIR/execution/screener_bridge.py"
    ;;

  selftest)
    # One command that proves the base: invariants, tape harness, EV parity, full suite.
    rc=0
    echo "== 1/3 tape (4 s microstructure harness) =="
    "$PYTHON_BIN" "$ROOT_DIR/execution/tape.py" --selfcheck || rc=1
    echo "== 2/3 executor EV parity (guardian grid) =="
    "$PYTHON_BIN" "$ROOT_DIR/execution/ev_parity.py" --poll 4 ${1+"$@"} || rc=1
    echo "== 3/3 test suite (every test file: tests/ + stock_scanner/tests) =="
    "$PYTHON_BIN" -m pytest "$ROOT_DIR/tests" "$ROOT_DIR/stock_scanner/tests" -q || rc=1
    if [[ $rc -ne 0 ]]; then echo "SELFTEST FAILED"; exit 1; fi
    echo "SELFTEST OK"
    ;;

  tape-report)
    "$PYTHON_BIN" "$ROOT_DIR/execution/tape.py" --report "$RUNTIME_DIR/tape" ${1+"$@"}
    ;;

  clean)
    rm -f "$RUNTIME_DIR/cockpit_briefing.json" "$RUNTIME_DIR/morning_prep.json" "$RUNTIME_DIR/nse_movers_cache.json"
    echo "Cleared cached briefing/prep files in $RUNTIME_DIR (SQLite ledger & armed triggers preserved)."
    ;;

  *)
    echo "Usage: $0 {start|watchdog|stop|status|preflight|radar|pulse|sl-audit|eod-review|briefing|prep|selftest|tape-report|screener-server|clean}"
    exit 1
    ;;
esac
