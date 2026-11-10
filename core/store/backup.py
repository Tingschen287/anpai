"""Daily ledger copies under backups/: one per day, the newest seven kept.

The copy goes through SQLite's online backup API into a temp file and is renamed
into place, so a crash mid-copy never leaves half a file that would pass for
today's backup, and a reader never sees a partly written one.
"""
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

KEEP = 7
NAME = re.compile(r"^ledger-(\d{8})\.sqlite$")
TEMP = ".tmp"


def name(now=None):
    day = (now or datetime.now(timezone.utc)).strftime("%Y%m%d")
    return f"ledger-{day}.sqlite"


def existing(directory):
    """Daily backups in directory, oldest first; anything else there is left alone."""
    directory = Path(directory)
    if not directory.is_dir():
        return []
    return sorted((path for path in directory.iterdir() if path.is_file() and NAME.match(path.name)),
                  key=lambda path: path.name)


def prune(directory, keep=KEEP):
    """Delete the oldest daily backups beyond keep; returns the paths removed."""
    if keep < 1:
        raise ValueError("keep must be at least 1")
    found = existing(directory)
    removed = found[:max(len(found) - keep, 0)]
    for path in removed:
        path.unlink(missing_ok=True)
    return removed


def daily(conn, directory, *, keep=KEEP, now=None):
    """Copy conn's ledger to directory/ledger-YYYYMMDD.sqlite, owner-only (0600).

    Returns the new path, or None when today's copy is already there.
    """
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = directory / name(now)
    if target.exists():
        return None
    temp = target.with_name(target.name + TEMP)
    temp.unlink(missing_ok=True)
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    os.chmod(temp, 0o600)  # a tight umask may have narrowed it; the copy is never wider
    try:
        copy = sqlite3.connect(str(temp))
        try:
            conn.backup(copy)
        finally:
            copy.close()
        handle = os.open(temp, os.O_WRONLY)
        try:
            os.fsync(handle)  # the copy's bytes are on disk before the rename publishes it
        finally:
            os.close(handle)
        os.replace(temp, target)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    prune(directory, keep)
    return target
