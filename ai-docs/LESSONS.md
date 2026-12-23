# LESSONS.md — dated mistakes and the rule that prevents a repeat

Every entry is one real event, one cause, and the rule that now stops it. Add a new entry
when a mistake costs money, a test, or an hour of trust. Do not delete old entries.

| Date | What happened | Cause | Rule now |
|---|---|---|---|
| 2026-12-03 | Desk went dark while `:8776` still looked configured. | `run_trader.sh start` backgrounded the Guardian from the calling shell, so the child died with the shell. | Start the Guardian detached from inside the script (and, since 2026-12-04, its watchdog too); prove it with `status`. |
| 2026-12-03 | Armed trigger fired with a stop inside the fresh noise band. | Levels were audited at arm time; the 15m option ATR grew from ₹2.05 to ₹6.04 in two minutes. | Re-audit any arm older than ~2 minutes before trusting its stop; re-confirm flow at fill. |
| 2026-12-03 | Mark showed ₹20.20, the exit filled ₹19.35. | `Px: mark(bid)` is optimistic on a 750-lot. | Treat the mark as optimistic; expect ₹0.4–0.9 pt worse at size. |
| 2026-12-04 | A latched SAFE MODE had no documented way to be cleared. | The latch was implemented; the exit was not. | `./run_trader.sh clear-safe-mode "<why>"`, reconciler first, logged, 30-min entry cooldown. |
| 2026-12-04 | `selftest` ran 41 of 104 tests and reported OK. | The command listed test files by name. | `selftest` runs the whole tree (`tests/`) and fails on doc drift. |
| 2026-12-23 | Trade #19 (`NIFTY PE`) fired on a single 4s spike and stopped `-₹1,127.88` on bounce. | Old `arm_trigger` used `confirm_polls=1` with no `5m/15m` flow acceleration (`d5`/`d15`) or `OFI` when telemetry was offline. | `arm_trigger` now defaults to `confirm_polls=2`, and compact radar surfaces `d5`/`d15` + Dhan Futures L2 `OFI`. |
| 2026-12-23 | Trade #20 (`NIFTY CE`) hit `+39.72%` (`+₹7,117` peak) yet closed `−₹89.80` at EOD entry fallback. | Synchronous `build_briefing()` froze Guardian's 4s loop (`GUARDIAN_WATCHDOG_RESTART`), `guardian_auto_trail` did not exist, and exit quote was `0`. | Guardian briefing refresh is async, `guardian_auto_trail` ratchets tiers upward (`+15/+22/+30/+40%`), and `last_known_marks` prevents zero-quote exit fallback. |
