"""Waiting out a full disk, so a job's worker does not die while its job runs elsewhere."""
from __future__ import annotations

import errno
import functools
import sqlite3
import tempfile
import time
from pathlib import Path

PAUSE = 10.0
_FULL = {errno.ENOSPC, errno.EDQUOT}
# What SQLite reports when it cannot write its files, or when they stay locked for long.
_SQLITE = {sqlite3.SQLITE_FULL, sqlite3.SQLITE_IOERR, sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_BUSY}

patient = False                      # only workers wait; a command should say what is wrong and end
waited = 0.0                         # seconds this process has spent waiting


def has_room(folder: Path, size: int = 1 << 20) -> bool:
    """Try it: free space figures do not include quotas."""
    try:
        with tempfile.TemporaryFile(dir=folder) as fh:
            fh.write(bytes(size))
            fh.flush()
    except OSError as exc:
        return exc.errno not in _FULL
    return True


def _pause(seconds: float) -> None:
    global waited
    time.sleep(seconds)
    waited += seconds


def wait_for_room(folder: Path) -> None:
    while not has_room(folder):
        _pause(PAUSE)


def _temporary(exc: Exception) -> bool:
    if isinstance(exc, sqlite3.OperationalError):
        return (getattr(exc, "sqlite_errorcode", None) or 0) & 0xFF in _SQLITE
    return isinstance(exc, OSError) and exc.errno in _FULL


def patiently(folder):
    """Make a function retry in workers for as long as the disk holding `folder()` is full."""
    def decorate(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            tries = 0
            while True:
                try:
                    return func(*args, **kwargs)
                except (OSError, sqlite3.OperationalError) as exc:
                    if not patient or not _temporary(exc):
                        raise
                    if has_room(folder()):       # room again by now, or some other trouble: do not try forever
                        tries += 1
                        if tries > 5:
                            raise
                        _pause(PAUSE / 10)
                    else:
                        _pause(PAUSE)
        return wrapper
    return decorate
