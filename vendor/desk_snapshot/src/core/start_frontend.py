#!/usr/bin/env python3
import subprocess
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from src.core.logging_setup import configure_logging


def main():
    frontend_dir = ROOT_DIR / "frontend" / "trading-ui"
    configure_logging()
    import logging
    logger = logging.getLogger("Frontend")
    
    # We use subprocess and wait so that this Python process stays alive.
    # This allows the orchestrator's PID identity checks (which look for this script's name in argv) to pass.
    try:
        proc = subprocess.Popen(
            ["npm", "run", "dev"],
            cwd=frontend_dir,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        assert proc.stdout is not None
        for line in proc.stdout:
            message = line.rstrip("\r\n")
            if message:
                logger.info("vite: %s", message)
        proc.wait()
    except KeyboardInterrupt:
        proc.terminate()
        proc.wait()

if __name__ == "__main__":
    main()
