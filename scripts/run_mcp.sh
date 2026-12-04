#!/usr/bin/env bash
# Repo-relative MCP launcher. No absolute interpreter, server or PYTHONPATH paths live in
# .mcp.json; this script resolves them from its own location and is portable across users
# and machines that share the same repository layout.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$HERE/.." && pwd)"
REPO_ROOT="$(cd "$PROJECT_ROOT/.." && pwd)"

PY="$PROJECT_ROOT/.venv/bin/python"
if [[ ! -x "$PY" ]]; then
  PY="$(command -v python3 || true)"
fi
if [[ -z "$PY" ]]; then
  echo "run_mcp.sh: python3 not found (looked for .venv/bin/python and python3 on PATH)" >&2
  exit 1
fi

export PYTHONPATH="$REPO_ROOT:$PROJECT_ROOT:$PROJECT_ROOT/execution${PYTHONPATH:+:$PYTHONPATH}"
exec "$PY" -u "$PROJECT_ROOT/mcp_server.py" "$@"
