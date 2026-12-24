#!/usr/bin/env bash
# Fails when session state, a database, an env file, a credential-shaped literal or a
# private key is committed to this repo. Run by CI and locally:
#
#   bash scripts/scan_secrets.sh
#
# The tracked tree is a public repo: `execution/runtime/` (sessions, ledgers, journals and
# heartbeats), `data/`, `logs/`, `.env*`, `.kite_session` and every `*.db` stay local.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

fail=0

if git ls-files | grep -E '^(execution/runtime/|data/|logs/)'; then
  echo "FAIL: runtime state, data or logs are tracked (they are gitignored session state)"
  fail=1
fi

if git ls-files | grep -E '(^|/)\.env($|\.)|(^|/)\.(kite|dhan)_session$|\.(db|sqlite3?)$'; then
  echo "FAIL: an env file, a broker session or a database is tracked"
  fail=1
fi

CREDENTIAL_NAME='(api[_-]?key|api[_-]?secret|access[_-]?token|request[_-]?token|client[_-]?secret|password)'

# 1. A quoted literal in code: `api_key = "…"` / `"access_token": "…"` (prose is skipped).
if git grep -n -I -E "${CREDENTIAL_NAME}[[:space:]]*[:=][[:space:]]*[\"'][A-Za-z0-9/+_-]{16,}[\"']" \
  -- . ':!*.md' ':!*.example'; then
  echo "FAIL: a credential-shaped literal is committed; rotate it and read it from .env"
  fail=1
fi

# 2. A config / env-style assignment with a long unquoted value.
if git grep -n -I -E "^[[:space:]]*${CREDENTIAL_NAME}[[:space:]]*[:=][[:space:]]*[A-Za-z0-9/+_-]{20,}[[:space:]]*$" \
  -- . ':!*.md' ':!*.example'; then
  echo "FAIL: a credential-shaped value is committed; rotate it and read it from .env"
  fail=1
fi

if git grep -n -I -E 'BEGIN [A-Z ]*PRIVATE KEY' -- .; then
  echo "FAIL: a private key is committed"
  fail=1
fi

if [[ "$fail" -eq 0 ]]; then
  echo "secrets-scan OK"
fi
exit "$fail"
