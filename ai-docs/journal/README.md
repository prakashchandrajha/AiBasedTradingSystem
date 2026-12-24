# Journal

One file per IST session: `YYYY-MM-DD.md`. Two writers:

- `paper_ledger.log_cio_decision` appends one line per decision:
  `HH:MM | ACTION | symbol | reason code or thesis first line | trade_id`.
- the agent adds its own lines (preflight verdict, phase changes, handover).

Files are gitignored (session state); this README is not. Tests write to a temporary
folder, never here. Only a real session or an agent adds a date file.

Minimum for a session: preflight verdict, the router doc at each phase change, every
accepted thesis, every `log_stand_aside` with the failing pillar, every exit with its
reason, the day's friction, and any handover.

The decision journal (`ai_cio_decisions`) and the tape stay in `execution/runtime/`,
which is gitignored. This folder is the human-readable summary, kept in the repo.
