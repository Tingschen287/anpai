"""Point 13 fixture for the real schedule scanner and event receipt path."""

import asyncio
import json
from concurrent.futures import Future

from core.identity.bridge import runtime_directory
from core.store.schedule_rules import Plan, parse_utc, utc_stamp

from .fake_claude import write_private
from .m4_schedule_due import ScheduleDue


REGISTER = '2026-11-22T15:00:00Z'
FIRST_A = '2026-11-22T15:05:00Z'
FIRST_B = '2026-11-22T15:15:00Z'
ASLEEP = '2026-11-22T15:50:00Z'
LATEST_A = '2026-11-22T19:05:00Z'
AWAKE = '2026-11-22T19:10:00Z'


class ScheduleRecovery(ScheduleDue):
    def __init__(self, testmode):
        super().__init__(testmode)
        self.root = self.backend.data_dir / 'run' / 'test'
        self.clock_file = self.root / 'm4-schedule-clock'
        self.attempt_file = self.root / 'm4-schedule-attempts.json'
        self.started = Future()

    def restore(self):
        try:
            utc = self.clock_file.read_text(encoding='utf-8')
        except FileNotFoundError:
            return False
        # prepare() runs before backend.start(), so the production poll
        # never sees wall time while reopening this fixture.
        self.runtime.schedule_override = parse_utc(utc)
        self.process_timezone = 'UTC'
        self.capture_attempts()
        self.watch_start()
        return True

    def watch_start(self):
        host = self.runtime.host
        start = host.start

        async def observe_start(plugin_id):
            try:
                return await start(plugin_id)
            finally:
                if plugin_id == 'schedule' and not self.started.done():
                    self.started.set_result(None)

        host.start = observe_start

    def setup(self, request):
        if (request.keys() != {'op', 'cmd', 'point', 'process_timezone', 'latest_already_confirmed',
                              'schedules', 'timezone'}
                or request['process_timezone'] != 'UTC'
                or type(request['latest_already_confirmed']) is not bool
                or not isinstance(request['schedules'], dict)
                or request['schedules'].keys() != {'A', 'B'}
                or self.clock_file.exists()):
            raise ValueError('expected a fresh UTC recovery fixture')
        plans = {plan_id: {'id': plan_id, 'kind': 'daily', 'schedule': rule,
                           'timezone': request['timezone']}
                 for plan_id, rule in request['schedules'].items()}
        for plan in plans.values():
            Plan.parse(plan)
        runtime_directory(self.root)
        self.runtime.schedule_override = parse_utc(REGISTER)
        self.watch_start()
        result = super().setup({'op': 'm4', 'cmd': 'setup', 'point': '12', 'process_timezone': 'UTC'})
        self.create(plans['A'])
        self.seed(FIRST_A)
        if request['latest_already_confirmed']:
            self.seed(LATEST_A)
            # Rewind the volatile scan cursor and clock. A's Event and
            # confirmation remain intact. B has not yet been registered.
            self.runtime._schedule_through = FIRST_A
            self.runtime.schedule_override = parse_utc(FIRST_A)
        self.create(plans['B'])
        self.seed(FIRST_B)
        self.capture_attempts()
        return result

    def create(self, plan):
        self.backend.handle('post_schedule_plans', {}, {}, plan,
                            {'Idempotency-Key': 'm4-13-plan-' + plan['id']})

    def seed(self, utc):
        self.submit(utc)
        if not self.pending.result(timeout=35):
            raise ValueError('schedule seed scan did not finish')

    def submit(self, utc):
        if self.pending is not None and not self.pending.done():
            raise ValueError('settle the pending schedule scan first')
        through = parse_utc(utc)
        self.runtime.schedule_override = through
        self.runtime._ensure_loop()

        async def scan():
            if self.runtime.schedule_builtin.state == 'initializing':
                await asyncio.wait_for(asyncio.wrap_future(self.started), timeout=30)
            return await self.runtime.scan_schedules(through, manual=True)

        self.pending = asyncio.run_coroutine_threadsafe(scan(), self.runtime.loop)

    def clock(self, request):
        if request.keys() != {'op', 'cmd', 'utc', 'wake'} or type(request['wake']) is not bool:
            raise ValueError('expected a UTC recovery clock tick')
        self.submit(request['utc'])
        write_private(self.clock_file, utc_stamp(self.runtime.schedule_override))
        return {'process_timezone': self.process_timezone}

    def capture_attempts(self):
        host = self.runtime.host
        emit = host.handlers['event.emit']

        async def record(plugin_id, params, authorization):
            if plugin_id == 'schedule':
                plan, _, nominal = params['dedupe_key'].partition(':')
                if ASLEEP < nominal <= AWAKE:
                    attempts = self.read_attempts()
                    attempts.append([plan, nominal])
                    write_private(self.attempt_file, json.dumps(attempts))
            return await emit(plugin_id, params, authorization)

        host.handlers['event.emit'] = record

    def read_attempts(self):
        try:
            return json.loads(self.attempt_file.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return []

    def observe(self, request):
        if request != {'op': 'm4', 'cmd': 'observe', 'name': 'recovery'}:
            raise ValueError('unsupported recovery observation')
        attempts = self.read_attempts()
        return {'observation': {'attempt_counts': {
            plan: sum(item[0] == plan for item in attempts) for plan in ('A', 'B')
        }}}
