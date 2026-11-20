"""Run the isolated quota acceptance service with wall and elapsed clocks."""
from datetime import datetime
import os
from pathlib import Path
import runpy
import sys


def install(M3, at):
    """Wrap M3.bind so the isolated service runs on one simulated clock.

    The wrapper owns a single `state` instant shared by quota.clock, event
    received_at and F4's clock command. F4 also advances the elapsed clock.
    The fixture's restore baseline
    (policy_saved) is pinned to this simulated clock, so a fault clear never
    brings back the real clock after simulated-window charges were persisted.
    reset_limits runs with sqlite._now swapped only for that one call.
    """
    original_bind = M3.bind

    def bind_with_clock(fixture):
        state = {'at': at}
        elapsed = 0

        def clock():
            return state['at']

        original_f4 = fixture.f4

        def f4_with_clock(r):
            nonlocal elapsed
            if 'clock' in r:
                parsed = datetime.fromisoformat(r['clock'])
                if parsed.tzinfo is None:
                    raise ValueError('clock needs timezone')
                state['at'] = parsed
            result = original_f4(r)
            elapsed += r.get('elapsed_seconds', 0)
            return result

        fixture.f4 = f4_with_clock
        original_bind(fixture)
        b = fixture.tm.backend
        saved = fixture.policy_saved
        fixture.policy_saved = (saved[0], saved[1], clock, saved[3])
        b.quota.clock = clock
        b.quota.elapsed = lambda: elapsed
        store = b.store
        original_record = store.record_event

        def record_with_clock(*args, **kwargs):
            # New event/thread timestamps must use the same simulated instant.
            if kwargs.get('received_at') is None:
                kwargs['received_at'] = clock().isoformat()
            return original_record(*args, **kwargs)

        store.record_event = record_with_clock
        original_reset = store.reset_limits

        def reset_with_clock(*args, **kwargs):
            from core.store import sqlite
            original_now = sqlite._now
            # Scoped to this call: reset_at and its idempotency row must match
            # the simulated clock, while every other request keeps real time.
            sqlite._now = lambda: clock().isoformat().replace('+00:00', 'Z')
            try:
                return original_reset(*args, **kwargs)
            finally:
                sqlite._now = original_now

        store.reset_limits = reset_with_clock

    M3.bind = bind_with_clock


def main():
    if os.environ.get('ANPAI_TEST_MODE') != '1' or sys.argv[1:3] != ['-m', 'core.api']:
        raise RuntimeError('quota fixture clock is only for the isolated test service')
    at = datetime.fromisoformat(os.environ['ANPAI_M3_FIXTURE_CLOCK'])
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError('quota fixture clock needs a timezone')
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from core.testing.m3fix import M3
    install(M3, at)
    sys.argv = ['core.api', *sys.argv[3:]]
    runpy.run_module('core.api', run_name='__main__', alter_sys=True)


if __name__ == '__main__':
    main()
