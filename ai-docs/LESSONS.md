# LESSONS.md — dated mistakes and the rule that prevents a repeat

Every entry is one real event, one cause, and the rule that now stops it. Add a new entry
when a mistake costs money, a test, or an hour of trust. Do not delete old entries.

| Date | What happened | Cause | Rule now |
|---|---|---|---|
| 2026-12-03 | Desk went dark while `:8776` still looked configured. | `run_trader.sh start` backgrounded the Guardian from the calling shell, so the child died with the shell. | Start the Guardian detached from inside the script (and, since 2026-12-04, its watchdog too); prove it with `status`. |
| 2026-12-03 | Armed trigger fired with a stop inside the fresh noise band. | Levels were audited at arm time; the 15m option ATR grew from ₹2.05 to ₹6.04 in two minutes. | Re-audit any arm older than ~2 minutes before trusting its stop; re-confirm flow at fill. |
| 2026-12-03 | Mark showed ₹20.20, the exit filled ₹19.35. | `Px: mark(bid)` is optimistic on a 750-lot. | Treat the mark as optimistic; expect ₹0.4–0.9 pt worse at size. |
| 2026-12-04 | A latched SAFE MODE had no documented way to be cleared. | The latch was implemented; the exit was not. | `./run_trader.sh clear-safe-mode "<why>"`, reconciler first, logged, 30-min entry cooldown. |
| 2026-12-04 | `selftest` ran 41 of 104 tests and reported OK. | The command listed test files by name. | `selftest` runs `tests` + `stock_scanner/tests` and fails on doc drift. |
