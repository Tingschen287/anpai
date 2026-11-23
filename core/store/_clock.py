"""Clock evidence shared by quota and channel writes."""
import ctypes
import json
import math
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from functools import cache
from pathlib import Path
from uuid import UUID, uuid4

FOREVER = '9999-12-31T23:59:59Z'
MARKS = ('@anpai-clock', 'INTERNAL', '/clock/invalid')
REFERENCES = ('@anpai-clock', 'INTERNAL', '/clock/reference')
SKEW = timedelta(hours=25)
# Darwin's MONOTONIC_RAW and Linux's BOOTTIME both advance during suspend.
_SUSPEND_CLOCK = getattr(time, 'CLOCK_MONOTONIC_RAW' if sys.platform == 'darwin' else 'CLOCK_BOOTTIME', None)
_PROCESS_ID = uuid4().hex


@cache
def boot_id():
    if _SUSPEND_CLOCK is not None:
        try:
            if sys.platform == 'darwin':
                value = ctypes.create_string_buffer(37)  # UUID and terminating NUL
                size = ctypes.c_size_t(len(value))
                sysctl = ctypes.CDLL(None).sysctlbyname
                sysctl.argtypes = (ctypes.c_char_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t),
                                   ctypes.c_void_p, ctypes.c_size_t)
                if sysctl(b'kern.bootsessionuuid', value, ctypes.byref(size), None, 0) == 0:
                    return f'darwin:{UUID(value.value.decode("ascii"))}'
            if sys.platform == 'linux':
                value = Path('/proc/sys/kernel/random/boot_id').read_text()
                try:
                    offsets = Path('/proc/self/timens_offsets').read_text().split()
                except FileNotFoundError:
                    offsets = []
                return f'linux:{UUID(value.strip())}:{",".join(offsets)}'
        except (AttributeError, OSError, ValueError):
            pass
    return None


def elapsed_time():
    return time.monotonic() if _SUSPEND_CLOCK is None else time.clock_gettime(_SUSPEND_CLOCK)


def stamp(value):
    return value.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


def parsed(value):
    try:
        at = datetime.fromisoformat(value)
        return at.astimezone(timezone.utc) if at.utcoffset() is not None else None
    except (TypeError, ValueError, OverflowError):
        return None


class WindowCheck:
    def __init__(self, store, wall, elapsed=None):
        self.store, self.wall = store, wall.astimezone(timezone.utc)
        self.tick = (elapsed or elapsed_time)()
        self.boot = boot_id() or f'process:{_PROCESS_ID}:{os.getpid()}'

    def invalid(self, identity, value, fits=True):
        key = json.dumps(identity, separators=(',', ':'))
        if self.store._conn.execute(
            'SELECT 1 FROM idempotency WHERE principal=? AND method=? AND path=? AND key=?',
            (*MARKS, key)).fetchone():
            return True
        at = parsed(value)
        reason = ('invalid time or window' if at is None or not fits else
                  'future time' if at - self.wall > SKEW else None)
        if reason:
            self.store.execute_idempotent(*MARKS, key, {}, lambda: (200, {
                'reason': reason, 'observed_at': stamp(self.wall)}), expires_at=FOREVER)
        return reason is not None

    def reference(self, key):
        """Return the projected floor and gap, or None for unusable evidence."""
        row = self.store._conn.execute(
            'SELECT response FROM idempotency WHERE principal=? AND method=? AND path=? AND key=?',
            (*REFERENCES, json.dumps(key))).fetchone()
        if row is None:
            return None, None
        try:
            prior = json.loads(row['response'])
            if not isinstance(prior, dict):
                return None
            boot, tick = prior.get('boot'), prior.get('tick')
            floor, gap = parsed(prior.get('floor')), parsed(prior.get('gap'))
            if (not isinstance(boot, str) or not boot or type(tick) not in (int, float)
                    or not math.isfinite(tick) or tick < 0 or floor is None
                    or 'gap' not in prior or (prior['gap'] is not None and gap is None)):
                return None
            if boot != self.boot:
                return None, gap
            if self.tick < tick:
                return None
            return floor + timedelta(seconds=self.tick - tick), gap
        except (TypeError, ValueError, OverflowError, RecursionError):
            return None

    def save_reference(self, key, floor, gap):
        record = {'boot': self.boot, 'tick': self.tick, 'floor': stamp(floor),
                  'gap': stamp(gap) if gap else None}
        self.store._conn.execute("""
            INSERT INTO idempotency (principal,method,path,key,request_hash,status_code,created_at,expires_at,response)
            VALUES (?,?,?,?,'',200,?,?,?)
            ON CONFLICT(principal,method,path,key) DO UPDATE
              SET created_at=excluded.created_at,response=excluded.response
        """, (*REFERENCES, json.dumps(key), stamp(self.wall), FOREVER, json.dumps(record)))

    def select(self, window, previous, latest, reference):
        if reference is None:
            return None
        floor, gap = reference
        candidate = window(self.wall)
        if (previous is not None and candidate < previous) or (gap is not None and candidate < gap):
            return None
        if floor is not None:
            return candidate if candidate == window(floor) else None
        # Across boots only the ledger can rule out a wall clock rollback.
        return candidate if latest is None or self.wall >= latest else None

    def charged(self, key):
        reference = self.reference(key)
        if reference is not None:
            floor, gap = reference
            if floor is None:
                self.save_reference(key, self.wall, gap)
