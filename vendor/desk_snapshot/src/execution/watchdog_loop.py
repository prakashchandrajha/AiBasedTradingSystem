#!/usr/bin/env python3
"""
Auto-Recovery Watchdog (Ponytail / Operations Daemon)
======================================================
A lightweight, zero-dependency, pure standard library process supervisor.
Monitors Wicket Keeper (`orchestrator.py monitor`) or Live Loop (`orchestrator.py live-loop`)
and automatically restarts them within 3 seconds if they exit unexpectedly or crash.

Usage:
    python3 watchdog_loop.py --cmd "python3 orchestrator.py monitor" --delay 3
    python3 watchdog_loop.py --cmd "python3 orchestrator.py live-loop" --delay 3
"""
import argparse
import datetime
import shlex
import subprocess
import sys
import time
from typing import List

try:
    from zoneinfo import ZoneInfo
    IST = ZoneInfo("Asia/Kolkata")
except Exception:
    IST = None


def now_ist_str() -> str:
    if IST:
        return datetime.datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def run_watchdog(command: str, delay: int = 3, max_restarts: int = 0) -> None:
    print(f"[{now_ist_str()}] 🛡️ Watchdog Operations Daemon started.")
    print(f"[{now_ist_str()}] 🎯 Supervising command: `{command}` (Restart delay: {delay}s)")
    
    restart_count = 0
    cmd_parts = shlex.split(command)
    
    while True:
        start_time = time.time()
        print(f"[{now_ist_str()}] 🚀 Launching process...")
        try:
            process = subprocess.Popen(cmd_parts)
            process.wait()
            exit_code = process.returncode
        except KeyboardInterrupt:
            print(f"\n[{now_ist_str()}] 🛑 Watchdog received KeyboardInterrupt. Shutting down gracefully.")
            break
        except Exception as exc:
            print(f"[{now_ist_str()}] ⚠️ Process launch error: {exc}")
            exit_code = -1
            
        elapsed = time.time() - start_time
        if exit_code == 0:
            print(f"[{now_ist_str()}] ✅ Process exited cleanly (code 0) after {elapsed:.1f}s.")
            break
        else:
            restart_count += 1
            print(f"[{now_ist_str()}] ⚠️ Process exited unexpectedly (code {exit_code}) after {elapsed:.1f}s.")
            if max_restarts > 0 and restart_count >= max_restarts:
                print(f"[{now_ist_str()}] 🛑 Max restarts ({max_restarts}) reached. Halting watchdog.")
                break
            print(f"[{now_ist_str()}] ⏳ Auto-recovering in {delay} seconds (Restart #{restart_count})...")
            time.sleep(delay)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Auto-Recovery Watchdog for Perpexicity Finance Operations")
    parser.add_argument("--cmd", type=str, required=True, help="Command string to execute and supervise (e.g., 'python3 orchestrator.py monitor')")
    parser.add_argument("--delay", type=int, default=3, help="Delay in seconds before restarting a crashed process (default: 3)")
    parser.add_argument("--max-restarts", type=int, default=0, help="Maximum number of auto-restarts before giving up (default: 0 = infinite)")
    args = parser.parse_args()
    
    run_watchdog(args.cmd, args.delay, args.max_restarts)
