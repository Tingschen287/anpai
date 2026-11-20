"""Clock evidence shared by quota and channel writes."""
import json
from datetime import datetime, timedelta, timezone
from time import monotonic

FOREVER = '9999-12-31T23:59:59Z'
MARKS = ('@anpai-clock', 'INTERNAL', '/clock/invalid')
SKEW = timedelta(hours=25)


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
        self.tick = (elapsed or monotonic)()
        self.refs = store._pending_clock_refs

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

    def select(self, key, window, previous):
        candidate = window(self.wall)
        if previous is None:
            return candidate
        prior = self.refs.get(key, self.store._clock_refs.get(key))
        if prior is None or prior[0] != previous or self.tick < prior[2]:
            prior = self.refs[key] = (previous, previous, self.tick)
        lower = window(prior[1] + timedelta(seconds=self.tick - prior[2]))
        return candidate if candidate == lower and candidate >= previous else None

    def charged(self, key, start):
        prior = self.refs.get(key, self.store._clock_refs.get(key))
        if prior is None or prior[0] != start:
            # Carry only the elapsed-time floor into a newly proven window.
            floor = self.wall if prior is None else prior[1] + timedelta(seconds=self.tick - prior[2])
            self.refs[key] = (start, max(start, floor), self.tick)
