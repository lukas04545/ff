"""Only one copy of the bot at a time: an exclusive lock on data/playground.lock (released by the OS when the
process ends, also after a crash) and the process ID in data/playground.pid. The RCE bot uses the same files to
see whether the playground bot runs and to stop it."""
from __future__ import annotations

import os
from pathlib import Path

ALREADY_RUNNING = 3          # exit code when another copy holds the lock


def try_lock(path: Path):
    """The open, locked file – or None if another process holds the lock."""
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a+")
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return f
    except OSError:
        f.close()
        return None


def claim(data_dir: Path):
    """Lock + write the PID. Returns the lock handle (keep it open while running) or None."""
    handle = try_lock(data_dir / "playground.lock")
    if handle is not None:
        (data_dir / "playground.pid").write_text(str(os.getpid()))
    return handle
