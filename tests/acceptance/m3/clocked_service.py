"""Run the isolated quota acceptance service with wall and elapsed clocks."""
from datetime import datetime
import os
from pathlib import Path
import runpy
import sys


def main():
    if os.environ.get('ANPAI_TEST_MODE') != '1' or sys.argv[1:3] != ['-m', 'core.api']:
        raise RuntimeError('quota fixture clock is only for the isolated test service')
    at = datetime.fromisoformat(os.environ['ANPAI_M3_FIXTURE_CLOCK'])
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError('quota fixture clock needs a timezone')
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from core.testing.m3fix import M3

    original_bind, original_f4 = M3.bind, M3.f4
    elapsed = 0

    def f4_with_clock(fixture, request):
        nonlocal elapsed
        result = original_f4(fixture, request)
        elapsed += request.get('elapsed_seconds', 0)
        return result

    def bind_with_clock(fixture):
        original_bind(fixture)
        quota = fixture.tm.backend.quota
        quota.clock = lambda: at
        quota.elapsed = lambda: elapsed
        store = fixture.tm.backend.store
        original_record = store.record_event

        def record_with_clock(*args, **kwargs):
            # F4 changes quota.clock as the test advances through midnight/DST.
            # New event/thread timestamps must use that same instant.
            if kwargs.get('received_at') is None:
                kwargs['received_at'] = quota.clock().isoformat()
            return original_record(*args, **kwargs)

        store.record_event = record_with_clock
        original_reset = store.reset_limits

        def reset_with_clock(*args, **kwargs):
            from core.store import sqlite
            original_now = sqlite._now
            sqlite._now = lambda: quota.clock().isoformat().replace('+00:00', 'Z')
            try:
                return original_reset(*args, **kwargs)
            finally:
                sqlite._now = original_now

        store.reset_limits = reset_with_clock

    M3.bind, M3.f4 = bind_with_clock, f4_with_clock
    sys.argv = ['core.api', *sys.argv[3:]]
    runpy.run_module('core.api', run_name='__main__', alter_sys=True)


if __name__ == '__main__':
    main()
