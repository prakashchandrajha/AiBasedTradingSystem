#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUNTIME_DIR="$ROOT_DIR/execution/runtime"
PID_FILE="$RUNTIME_DIR/guardian.pid"
LOG_FILE="$RUNTIME_DIR/guardian.log"
WATCHDOG_PID_FILE="$RUNTIME_DIR/guardian_watchdog.pid"
WATCHDOG_LOG_FILE="$RUNTIME_DIR/guardian_watchdog.log"

# Same interpreter resolution as scripts/run_mcp.sh: an explicit PYTHON_BIN wins, then the
# repo's own .venv, then python3 from PATH. A hard-coded interpreter path made this script
# machine-specific and skipped the venv the MCP launcher uses.
if [[ -z "${PYTHON_BIN:-}" ]]; then
  if [[ -x "$ROOT_DIR/.venv/bin/python" ]]; then
    PYTHON_BIN="$ROOT_DIR/.venv/bin/python"
  else
    PYTHON_BIN="$(command -v python3 || true)"
  fi
fi
if [[ -z "${PYTHON_BIN:-}" ]]; then
  echo "run_trader.sh: python3 not found (looked for PYTHON_BIN, .venv/bin/python and python3 on PATH)" >&2
  exit 1
fi

mkdir -p "$RUNTIME_DIR"
export PYTHONPATH="$ROOT_DIR/..:$ROOT_DIR:${PYTHONPATH:-}"

cmd="${1:-status}"
if [[ $# -gt 0 ]]; then
  shift
fi

pid_running() {
  local pid_file="$1" pid
  if [[ -f "$pid_file" ]]; then
    pid="$(cat "$pid_file" 2>/dev/null || true)"
    if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
      return 0
    fi
  fi
  return 1
}

is_running() { pid_running "$PID_FILE"; }

start_guardian() {
  nohup "$PYTHON_BIN" -u "$ROOT_DIR/execution/trade/guardian.py" "$@" > "$LOG_FILE" 2>&1 &
  local pid=$!
  echo "$pid" > "$PID_FILE"
  sleep 1
  if kill -0 "$pid" 2>/dev/null; then
    echo "Guardian started (PID $pid) | Log: $LOG_FILE"
    return 0
  fi
  echo "Guardian failed to start. Check $LOG_FILE"
  return 1
}

start_watchdog() {
  nohup "$PYTHON_BIN" -u "$ROOT_DIR/execution/trade/guardian.py" --watchdog "$@" > "$WATCHDOG_LOG_FILE" 2>&1 &
  local pid=$!
  echo "$pid" > "$WATCHDOG_PID_FILE"
  sleep 1
  if kill -0 "$pid" 2>/dev/null; then
    echo "Watchdog started (PID $pid) | Log: $WATCHDOG_LOG_FILE"
    return 0
  fi
  echo "Watchdog failed to start. Check $WATCHDOG_LOG_FILE"
  return 1
}

case "$cmd" in
  start)
    # Guardian AND the outside-the-loop watchdog. Protection must not depend on the
    # operator remembering a second command: a Guardian crash with no watchdog leaves
    # stops unenforced until someone notices.
    if is_running; then
      echo "Guardian already running (PID $(cat "$PID_FILE"))."
    else
      start_guardian ${1+"$@"} || exit 1
    fi
    if pid_running "$WATCHDOG_PID_FILE"; then
      echo "Watchdog already running (PID $(cat "$WATCHDOG_PID_FILE"))."
    else
      start_watchdog ${1+"$@"} || exit 1
    fi
    ;;

  watchdog)
    exec "$PYTHON_BIN" "$ROOT_DIR/execution/trade/guardian.py" --watchdog ${1+"$@"}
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
    # Stop the watchdog LAST: otherwise it sees a stale heartbeat and restarts the
    # Guardian we just stopped.
    if pid_running "$WATCHDOG_PID_FILE"; then
      pid="$(cat "$WATCHDOG_PID_FILE")"
      kill "$pid" 2>/dev/null || true
      rm -f "$WATCHDOG_PID_FILE"
      echo "Watchdog stopped (PID $pid)."
    else
      rm -f "$WATCHDOG_PID_FILE"
      echo "Watchdog is not running."
    fi
    ;;

  clear-safe-mode)
    # The ONLY way a latched SAFE MODE is ever cleared. Needs a reason, records the
    # operator, runs the reconciler first and starts the 30-minute entry cooldown.
    if [[ -z "${1:-}" ]]; then
      echo "Usage: $0 clear-safe-mode \"<why the desk is being re-armed>\" [--operator NAME] [--force]"
      echo "A reason is mandatory: the clear is logged and must be reviewable afterwards."
      exit 2
    fi
    exec "$PYTHON_BIN" "$ROOT_DIR/execution/core/safe_mode_control.py" clear "$@"
    ;;

  status)
    if is_running; then
      echo "Guardian: RUNNING (PID $(cat "$PID_FILE"))"
    else
      echo "Guardian: STOPPED"
    fi
    if pid_running "$WATCHDOG_PID_FILE"; then
      echo "Watchdog: RUNNING (PID $(cat "$WATCHDOG_PID_FILE"))"
    else
      echo "Watchdog: STOPPED"
    fi
    "$PYTHON_BIN" - <<'PY'
import json
from pathlib import Path
from execution.data.screener_bridge import is_bridge_running
from execution.cockpit.trader_cockpit import get_cockpit

print("Screener Bridge (:8776):", json.dumps(is_bridge_running()))
hb = Path("execution/runtime/guardian_heartbeat.json")
if hb.exists():
    print("Heartbeat:", hb.read_text().strip())
c = get_cockpit()
print("Authority:", json.dumps(c.get_trading_authority(), indent=2, default=str))
PY
    ;;

  briefing)
    "$PYTHON_BIN" -c 'from execution.cockpit.trader_cockpit import get_cockpit; print(get_cockpit().build_briefing(force_refresh=True)["formatted_text"])'
    ;;

  prep)
    "$PYTHON_BIN" -c 'from execution.cockpit.trader_cockpit import get_cockpit; print(get_cockpit().build_morning_prep(force_refresh_nse=True)["formatted_text"])'
    ;;

  preflight)
    "$PYTHON_BIN" "$ROOT_DIR/execution/cockpit/cio_helper.py" preflight ${1+"$@"}
    ;;

  pulse)
    "$PYTHON_BIN" "$ROOT_DIR/execution/cockpit/cio_helper.py" pulse ${1+"$@"}
    ;;

  radar)
    "$PYTHON_BIN" "$ROOT_DIR/execution/cockpit/cio_helper.py" radar ${1+"$@"}
    ;;

  sl-audit)
    "$PYTHON_BIN" "$ROOT_DIR/execution/cockpit/cio_helper.py" sl-audit ${1+"$@"}
    ;;

  eod-review)
    "$PYTHON_BIN" "$ROOT_DIR/execution/cockpit/cio_helper.py" eod-review ${1+"$@"}
    ;;

  screener-server)
    exec "$PYTHON_BIN" "$ROOT_DIR/execution/data/screener_bridge.py"
    ;;

  screener-status)
    "$PYTHON_BIN" -c 'import json; from execution.data.screener_bridge import is_bridge_running; print(json.dumps(is_bridge_running(), indent=2))'
    ;;

  ui)
    UI_DIR="$ROOT_DIR/frontend/my-trading-ui"
    if [[ -d "$UI_DIR" ]] && command -v npm >/dev/null 2>&1; then
      if [[ ! -f "$UI_DIR/dist/index.html" ]] || [[ -n "$(find "$UI_DIR/src" -type f -newer "$UI_DIR/dist/index.html" 2>/dev/null || true)" ]]; then
        npm --prefix "$UI_DIR" run build
      fi
    fi
    exec "$PYTHON_BIN" "$ROOT_DIR/execution/cockpit/pnl_ui_server.py" ${1+"$@"}
    ;;

  ui-server)
    exec "$PYTHON_BIN" "$ROOT_DIR/execution/cockpit/pnl_ui_server.py" ${1+"$@"}
    ;;

  selftest)
    # One command that proves the base: tape harness, EV parity, doc drift, full suite.
    rc=0
    echo "== 1/5 tape (4 s microstructure harness) =="
    "$PYTHON_BIN" "$ROOT_DIR/execution/data/tape.py" --selfcheck || rc=1
    echo "== 2/5 executor EV parity (guardian grid) =="
    "$PYTHON_BIN" "$ROOT_DIR/execution/analytics/ev_parity.py" --poll 4 ${1+"$@"} || rc=1
    echo "== 3/5 doc drift (every emitted reason code is in ai-docs/04_execution_failures.md) =="
    "$PYTHON_BIN" "$ROOT_DIR/execution/tools/doc_drift.py" --check || rc=1
    echo "== 4/5 doc contract (template sections, tool names and file paths in ai-docs/) =="
    "$PYTHON_BIN" "$ROOT_DIR/execution/tools/doc_contract.py" --check || rc=1
    echo "== 5/5 test suite (tests/, including tests/modules) =="
    "$PYTHON_BIN" -m pytest "$ROOT_DIR/tests" -q || rc=1
    if [[ $rc -ne 0 ]]; then echo "SELFTEST FAILED"; exit 1; fi
    echo "SELFTEST OK"
    ;;

  tape-report)
    "$PYTHON_BIN" "$ROOT_DIR/execution/data/tape.py" --report "$RUNTIME_DIR/tape" ${1+"$@"}
    ;;

  dhan-status)
    "$PYTHON_BIN" -m execution.data.dhan_feed --status
    ;;

  dhan-iv-backfill)
    if [[ $# -eq 0 ]]; then
      "$PYTHON_BIN" -m execution.data.dhan_feed --backfill-iv NIFTY BANKNIFTY
    else
      "$PYTHON_BIN" -m execution.data.dhan_feed --backfill-iv "$@"
    fi
    ;;

  clean)
    rm -f "$RUNTIME_DIR/cockpit_briefing.json" "$RUNTIME_DIR/morning_prep.json" "$RUNTIME_DIR/nse_movers_cache.json"
    echo "Cleared cached briefing/prep files in $RUNTIME_DIR (SQLite ledger & armed triggers preserved)."
    ;;

  *)
    echo "Usage: $0 {start|watchdog|stop|clear-safe-mode|status|preflight|radar|pulse|sl-audit|eod-review|briefing|prep|ui|ui-server|selftest|tape-report|dhan-status|dhan-iv-backfill|screener-server|screener-status|clean}"
    exit 1
    ;;
esac
