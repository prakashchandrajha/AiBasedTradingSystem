import os
import sys
import fcntl
from pathlib import Path

_lock_fd = None

def acquire_singleton_lock(name: str) -> None:
    """
    Acquires an exclusive, non-blocking lock on a file in the runtime directory.
    If the lock cannot be acquired, the process exits immediately.
    """
    global _lock_fd
    runtime_dir = Path(__file__).resolve().parent.parent.parent / "runtime"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    
    lock_path = runtime_dir / f"{name}.lock"
    
    try:
        _lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o666)
        fcntl.flock(_lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, OSError):
        print(f"CRITICAL ERROR: Another instance of '{name}' is already running! Singleton lock failed.", file=sys.stderr)
        sys.exit(1)
