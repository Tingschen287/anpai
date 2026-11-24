"""Point 14 drives delivery faults at the real stdio receipt boundary."""
import json

from core.plugin_host import PluginError
from core.store import StoreError

from .fake_claude import write_private
from .m4_schedule_due import PersistentScheduleClock


_SCENARIOS = {'fail-before', 'lose-ack', 'always-fail'}
_PLAN = {'id': 'daily', 'kind': 'daily', 'schedule': '5 0 * * *', 'timezone': 'Asia/Taipei'}


class ScheduleRetry(PersistentScheduleClock):
    def __init__(self, testmode):
        super().__init__(testmode, '14')
        self.fault_file = self.root / 'm4-schedule-14-fault.json'

    def setup(self, request):
        if (request.keys() != {'op', 'cmd', 'point', 'process_timezone', 'scenario'}
                or request['process_timezone'] != 'UTC' or request['scenario'] not in _SCENARIOS
                or self.clock_file.exists()):
            raise ValueError('expected a fresh UTC retry fixture')
        self.enable('2026-11-22T16:00:00Z')
        self.save_fault({'scenario': request['scenario'], 'armed': False, 'fault_hits': []})
        self.watch_fault()
        self.create(_PLAN)
        return {'plan': _PLAN['id']}

    def restore(self):
        if not super().restore():
            return False
        self.watch_fault()
        return True

    def fault(self, request):
        state = self.read_fault()
        if request != {'op': 'm4', 'cmd': 'fault', 'action': 'arm', 'boundary': state['scenario']}:
            raise ValueError('unsupported schedule fault')
        state['armed'] = True
        self.save_fault(state)
        return {'armed': state['scenario']}

    def read_fault(self):
        return json.loads(self.fault_file.read_text(encoding='utf-8'))

    def save_fault(self, state):
        write_private(self.fault_file, json.dumps(state))

    def watch_fault(self):
        host = self.runtime.host
        emit = host.handlers['event.emit']
        host.clock = lambda: self.runtime.schedule_now().timestamp()

        async def inject(plugin_id, params, authorization):
            if plugin_id != 'schedule':
                return await emit(plugin_id, params, authorization)
            state = self.read_fault()
            if not state['armed']:
                return await emit(plugin_id, params, authorization)
            scenario = state['scenario']
            if scenario == 'lose-ack':
                await emit(plugin_id, params, authorization)
            state['fault_hits'].append(scenario)
            state['armed'] = scenario == 'always-fail'
            self.save_fault(state)
            if scenario == 'lose-ack':
                host._fail(self.runtime.schedule_builtin, 'lost', 'test disconnected before event ACK')
                raise PluginError('test disconnected before event ACK')
            raise StoreError('CONFLICT')

        host.handlers['event.emit'] = inject

    def settle(self, request):
        super().settle(request)
        # A failed delivery is settled once its durable result is written.
        return {'idle': True}

    def observe(self, request):
        if request != {'op': 'm4', 'cmd': 'observe', 'name': 'after-first'}:
            raise ValueError('unsupported retry observation')
        return {'observation': {'fault_hits': self.read_fault()['fault_hits']}}
