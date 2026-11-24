"""Exercise schedule delivery through the production M3 pipeline."""
import asyncio
from datetime import timedelta
from pathlib import Path
import sys

from core.store.schedule_rules import parse_utc, utc_stamp

from .effect_probe import Effects
from .m4_schedule_due import ScheduleDue
from .wake_fix import handle as wake


PLAN = {'id': 'daily', 'kind': 'daily', 'schedule': '5 0 * * *', 'timezone': 'Asia/Taipei'}
DUE = '2026-11-22T16:05:00Z'
NETWORK = frozenset({'socket.connect', 'socket.sendto', 'socket.sendmsg', 'socket.getaddrinfo',
                     'socket.gethostbyname', 'socket.gethostbyaddr', 'socket.getnameinfo'})
PROCESS = frozenset({'subprocess.Popen', 'os.system', 'os.posix_spawn', 'os.spawn',
                     'os.exec', 'os.fork', 'os.forkpty'})

# Install the probe before any imports from the shipped plugin. The manifest on
# disk and the plugin itself retain their original bytes.
PLUGIN_PROBE = f'''
from pathlib import Path
import runpy
import sys

log, script = sys.argv[1:]

def record(kind):
    with open(log, "a", encoding="utf-8") as stream:
        print(kind, file=stream)

def audit(event, args):
    if event in {sorted(NETWORK | PROCESS)!r}:
        record(event)
        raise RuntimeError("unexpected schedule plugin effect")

sys.addaudithook(audit)
record("active")
sys.path.insert(0, str(Path(script).resolve().parent))
sys.argv = [script]
runpy.run_path(script, run_name="__main__")
'''


class RouteEffects(Effects):
    def audit(self, event, args):
        super().audit(event, args)
        if event in NETWORK:
            raise RuntimeError('unexpected outbound call in schedule fixture')


class ScheduleRoute(ScheduleDue):
    def __init__(self, testmode):
        super().__init__(testmode)
        self.m3 = testmode.m3

    def setup(self, request):
        if (request.keys() - {'listener_sender_id'} != {'op', 'cmd', 'point', 'process_timezone', 'route'}
                or request['process_timezone'] != 'UTC'
                or request['route'] not in ('ignore', 'list', 'wake', 'exhausted')
                or self.runtime.schedule_override is not None):
            raise ValueError('expected a fresh UTC schedule routing fixture')
        self.runtime.schedule_override = parse_utc('2026-11-22T16:00:00Z')
        self.dedupe_key = f"{PLAN['id']}:{DUE}"
        self.plugin_log = self.m3.tm.state / 'schedule-plugin-effects.log'
        connection = self.runtime.schedule_builtin
        if connection is None or connection.state == 'running':
            raise ValueError('expected a stopped built-in schedule plugin')
        connection.manifest['run'][3:] = ['-I', '-B', '-c', PLUGIN_PROBE, str(self.plugin_log),
                                          str(connection.cwd / 'plugin.py')]

        self.effects = RouteEffects(self.m3)
        self.effects.selftest()
        super().setup({'op': 'm4', 'cmd': 'setup', 'point': '12', 'process_timezone': 'UTC'})
        if not self.plugin_log.is_file():
            raise ValueError('schedule plugin audit did not start')
        # First start the stdio plugin. The M3 CLI fixture then restricts all
        # subsequent process spawns to the offline worker and its identity probe.
        wake(self.m3, {'action': 'install_cli_fixture'})

        self.m3.f2({'action': 'triage', 'triage': {'mode': 'fixed', 'result': {
            'category': 'note', 'urgency': 'normal', 'summary': 'synthetic schedule event'}}})
        exhausted = request['route'] == 'exhausted'
        route = 'wake' if exhausted else request['route']
        self.m3.f4({'limits': {'bot': {'tokens': 100, 'runs': 10},
                               'source': {'wakeups': 0 if exhausted else 10},
                               'thread': {'turns': 10, 'hops': 8},
                               'global': {'tokens': 100, 'runs': 10, 'wakeups': 10}}})
        _, bot = self.backend.handle('post_bots', {}, {}, {
            'name': 'schedule fixture', 'avatar': 'S', 'type': 'worker', 'mode': 'resident',
            'executors': [{'cli': 'claude-code', 'model': 'fixture', 'effort': 'low'}],
            'studio': 'm3', 'brief': 'm3/brief.md', 'trust': 'owner',
            'listen': {'version': 1, 'rules': [
                {'match': {'source': 'schedule', 'sender_id': request.get('listener_sender_id', 'schedule')},
                 'route': route}]}},
            {'Idempotency-Key': 'm4-15-listener'})
        self.backend.handle('post_schedule_plans', {}, {}, PLAN,
                            {'Idempotency-Key': 'm4-15-plan'})
        self.limit_before = self.source_usage()
        return {'plan': PLAN['id'], 'bot_id': bot['id']}

    def source_usage(self):
        return sum(row['used'] for row in self.backend.store.list_limits()
                   if (row['scope'], row['key'], row['metric']) == ('source', 'schedule', 'wakeups'))

    async def scan(self, through):
        accepted = await super().scan(through)
        if accepted and through >= parse_utc(DUE):
            async with asyncio.timeout(15):
                while not self.settled():
                    await asyncio.sleep(.01)
        return accepted

    def settled(self):
        event = self.runtime.plans.event_by_key(self.dedupe_key)
        if event is None:
            return False
        status = event['processing']['status']
        if status in ('limited', 'failed'):
            return True
        if event['route'] == 'wake':
            return bool(self.backend.store.list_action_invocations(event_id=event['id'])['items'])
        return event['route'] is not None and status == 'recovered'

    def step(self, request):
        if request != {'op': 'm4', 'cmd': 'step', 'name': 'redeliver'} or not self.settled():
            raise ValueError('expected a settled schedule event to redeliver')

        async def redeliver():
            async with self.runtime._schedule_lock:
                first_acks = self.event_acks()
                before = utc_stamp(parse_utc(DUE) - timedelta(seconds=1))
                result = await self.runtime.host.scan_schedule(self.runtime.schedule_builtin, {
                    'utc': DUE, 'plans': [PLAN | {'after_utc': before}]})
                if not result['accepted'] or self.event_acks() != first_acks + 1:
                    raise ValueError('schedule replay did not complete a new event.emit round trip')
                return result

        return self.m3.submit(redeliver)

    def event_acks(self):
        return sum('event_ack_id' in call for call in self.effects.snapshot())

    def observe(self, request):
        if request != {'op': 'm4', 'cmd': 'observe', 'name': 'dispatch'}:
            raise ValueError('unsupported schedule route observation')
        calls = self.effects.snapshot()
        plugin_calls = self.plugin_log.read_text(encoding='utf-8').splitlines()
        if not plugin_calls or plugin_calls[0] != 'active':
            raise ValueError('missing schedule plugin audit')
        program = str(Path(__file__).with_name('external_cli.py'))
        launches = [call for call in calls if call['kind'] == 'subprocess.Popen' and
                    call['argv'][:4] == [sys.executable, '-I', '-B', program]]
        return {'observation': {
            'launches': launches,
            'limit_delta': self.source_usage() - self.limit_before,
            'external_sends': (sum(call['kind'] in NETWORK or call['kind'] == 'plugin.request' for call in calls)
                               + sum(kind in NETWORK for kind in plugin_calls)),
            'plugin_direct_launches': sum(kind in PROCESS for kind in plugin_calls)}}
