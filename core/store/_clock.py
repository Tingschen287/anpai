"""Clock evidence shared by quota and channel writes."""
import ctypes
import json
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
        """Project the lower bound and retain any unresolved cross-boot boundary."""
        row = self.store._conn.execute(
            'SELECT response FROM idempotency WHERE principal=? AND method=? AND path=? AND key=?',
            (*REFERENCES, json.dumps(key))).fetchone()
        if row is None:
            return None, None
        prior = json.loads(row['response'])
        gap = parsed(prior.get('gap'))
        if prior['boot'] != self.boot or self.tick < prior['tick']:
            return None, gap
        return parsed(prior['floor']) + timedelta(seconds=self.tick - prior['tick']), gap

    def save_reference(self, key, floor, gap):
        record = {'boot': self.boot, 'tick': self.tick, 'floor': stamp(floor),
                  'gap': stamp(gap) if gap else None}
        self.store._conn.execute("""
            INSERT INTO idempotency (principal,method,path,key,request_hash,status_code,created_at,expires_at,response)
            VALUES (?,?,?,?,'',200,?,?,?)
            ON CONFLICT(principal,method,path,key) DO UPDATE
              SET created_at=excluded.created_at,response=excluded.response
        """, (*REFERENCES, json.dumps(key), stamp(self.wall), FOREVER, json.dumps(record)))

    def select(self, key, window, previous):
        candidate = window(self.wall)
        floor, gap = self.reference(key)
        if ((previous is not None and candidate < previous) or (gap is not None and candidate < gap)):
            return None
        if floor is not None:
            return candidate if candidate == window(floor) else None
        if previous is None:
            return candidate
        if candidate == previous:
            # A legacy receipt or a new boot can only prove the original window.
            self.save_reference(key, previous, gap)
            return candidate
        return None

    def charged(self, key):
        floor, gap = self.reference(key)
        if floor is None:
            self.save_reference(key, self.wall, gap)
