"""The run lock: data/run.lock, held by the job for as long as it runs.

The OS frees it when the process ends, even when the process is killed, so it is the
reliable answer to "is a run going on?". A job_runs row with no end only says a run
started and never wrote its end: it may still be going, or it may have died.
"""
from __future__ import annotations

import os
from pathlib import Path


def path(cfg) -> Path:
    return cfg.path(cfg.storage.state_db).parent / "run.lock"


def acquire(cfg):
    """Exclusive lock for the duration of a run (an open file), or None if a run holds it."""
    p = path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    fh = open(p, "a+")
    try:
        if os.name == "nt":
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


def release(fh) -> None:
    try:
        if os.name == "nt":
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    except OSError:
        pass
    fh.close()  # closing also frees an flock


def held(cfg) -> bool:
    """True while a run holds the lock. Takes and frees it at once when it is free."""
    fh = acquire(cfg)
    if fh is None:
        return True
    release(fh)
    return False
