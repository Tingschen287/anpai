"""Run point 14's isolated service with one simulated quota/event clock."""
from datetime import datetime
import os
from pathlib import Path
import runpy
import sys


def main():
    if os.environ.get('ANPAI_TEST_MODE') != '1' or sys.argv[1:3] != ['-m', 'core.api']:
        raise RuntimeError('point 14 clock is only for the isolated test service')
    at = datetime.fromisoformat(os.environ['ANPAI_M3_POINT14_CLOCK'])
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError('point 14 fixture clock needs a timezone')
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from core.testing.m3fix import M3

    original_bind = M3.bind

    def bind_with_clock(fixture):
        original_bind(fixture)
        quota = fixture.tm.backend.quota
        quota.clock = lambda: at
        store = fixture.tm.backend.store
        original_record = store.record_event

        def record_with_clock(*args, **kwargs):
            # F4 changes quota.clock as the test advances through midnight/DST.
            # New event/thread timestamps must use that same instant.
            if kwargs.get('received_at') is None:
                kwargs['received_at'] = quota.clock().isoformat()
            return original_record(*args, **kwargs)

        store.record_event = record_with_clock

    M3.bind = bind_with_clock
    sys.argv = ['core.api', *sys.argv[3:]]
    runpy.run_module('core.api', run_name='__main__', alter_sys=True)


if __name__ == '__main__':
    main()
