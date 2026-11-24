"""Point 13 fixture for the real schedule scanner and event receipt path."""

import json

from core.store.schedule_rules import Plan, parse_utc

from .fake_claude import write_private
from .m4_schedule_due import PersistentScheduleClock


REGISTER = '2026-11-22T15:00:00Z'
FIRST_A = '2026-11-22T15:05:00Z'
FIRST_B = '2026-11-22T15:15:00Z'
LATEST_A = '2026-11-22T19:05:00Z'


class ScheduleRecovery(PersistentScheduleClock):
    def __init__(self, testmode):
        super().__init__(testmode, '13')
        self.attempt_file = self.root / 'm4-schedule-attempts.json'
        self.phase = 'normal'

    def restore(self):
        if not super().restore():
            return False
        self.capture_attempts()
        return True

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
        self.phase = 'seed'
        self.capture_attempts()
        result = self.enable(REGISTER)
        self.create(plans['A'])
        self.seed(FIRST_A)
        if request['latest_already_confirmed']:
            self.seed(LATEST_A)
            # Rewind the volatile scan cursor and clock. A's Event and
            # confirmation remain intact. B has not yet been registered.
            self.runtime._schedule_through['A'] = FIRST_A
            self.runtime.schedule_override = parse_utc(FIRST_A)
        self.create(plans['B'])
        self.seed(FIRST_B)
        return result

    def seed(self, utc):
        self.submit(utc)
        if not self.pending.result(timeout=35):
            raise ValueError('schedule seed scan did not finish')
        write_private(self.clock_file, utc)

    def clock(self, request):
        self.phase = 'recovery' if request.get('wake') else 'normal'
        return super().clock(request)

    def capture_attempts(self):
        host = self.runtime.host
        emit = host.handlers['event.emit']

        async def record(plugin_id, params, authorization):
            if plugin_id == 'schedule':
                plan, _, nominal = params['dedupe_key'].partition(':')
                attempts = self.read_attempts()
                attempts.append([plan, nominal, self.phase])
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
        counts = {plan: sum(item[0] == plan and item[2] == 'recovery' for item in attempts)
                  for plan in ('A', 'B')}
        return {'observation': {'attempt_counts': counts, 'attempts': attempts}}
