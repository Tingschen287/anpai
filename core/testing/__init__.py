"""Test mode for core.api: the scripted `fake` connector, fault injection, recovery cycles and
content fixtures (README.md here).

Loaded only by `python3.12 -m core.api --test-config <file>` together with ANPAI_TEST_MODE=1; half
of that request refuses to start. The packaged App passes neither and a production start never
imports this package. The control socket `run/test/control.sock` existing means test mode; its
status op returns test_mode true. Public routes, including GET /v1/status, stay on the contract."""
import json
import os
import re
import secrets
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

from core.backend.decisions import expire_due
from core.backend.events import atomic, rows
from core.backend.registry import LOCAL
from core.backend.sessions import lease_view, live, now, save_text
from core.connectors.service import ClaudeCode
from core.identity.bridge import runtime_directory
from core.store import StoreError

from .control import ControlServer
from .fake_claude import write_private
from .m3fix import M3, M3_BOUNDARIES, TEXT, missing, parse_config, product_scan
from .m4fix import M4
from .m5_control import M5Control, private_root
from .msfix import MS

ENV = 'ANPAI_TEST_MODE'
FAKE = Path(__file__).with_name('fake_claude.py')
EXIT = 86  # status of a process ended by an exit_at_<boundary> fault
FOREIGN = 'test:foreign'
BOUNDARY = re.compile(
    r'(pause|exit)_at_(message_saved|output_published|decision_saved|run_finished|review_saved|'
    r'inbox_before_start|inbox_input_started|handoff_inbox_committed|'
    + '|'.join(M3_BOUNDARIES) + ')')
HOLD = ('queued', 'running', 'unknown')
STEPS = {'text': {'split'}, 'stream': {'count', 'interval'}, 'tool_result': {'is_error'},
         'run': {'stdin', 'unreachable'}, 'sleep': set(), 'wait': set(), 'result': {'message', 'usage'},
         'exit': set(), 'die': set()}
TYPES = {'text': str, 'stream': str, 'tool_result': str, 'message': str, 'stdin': str, 'split': int, 'count': int,
         'interval': (int, float), 'sleep': (int, float), 'exit': int, 'is_error': bool, 'unreachable': bool,
         'wait': bool, 'die': bool, 'run': list, 'usage': dict}
RECEIPT = [{'result': 'error'}]  # Claude's answer to SIGINT, then exit 0
DEFAULT = {'steps': [{'text': 'fake reply\n'}, {'result': 'success'}]}
ASK = ['anpai', 'ask', '--context', 'fault: service unreachable', '--option', 'yes', '--option', 'no',
       '--recommend', 'yes']
CANNED = {'claude_logged_out': [{'result': 'error', 'message': 'Invalid API key · Please run /login'}, {'exit': 1}],
          'model_unreachable': [{'result': 'error', 'message': 'API Error: Connection error.'}, {'exit': 1}],
          'service_unreachable': [{'run': ASK, 'unreachable': True}, {'result': 'error'}],
          'still_writing': [{'stream': 'still {n}\n'}],
          'missing_final_receipt': [{'text': 'partial\n'}, {'exit': 0}],
          'hard_timeout': [{'sleep': 30}],
          'side_effect_unbounded': [{'run': [sys.executable, '-c',
                                             'open("side-effect.txt","w").write("held\\n")']}, {'exit': 0}]}
LATE = [{'result': 'error'}, {'text': 'late after the receipt\n'}, {'result': 'success'}, {'exit': 0}]


def activate(path, environ, data_dir):
    """TestMode for --test-config plus ANPAI_TEST_MODE=1; None when neither is given. Test mode
    also needs an explicit --data-dir, so faults never reach the default ~/.anpai ledger."""
    flag = environ.get(ENV, '')
    if path is None and not flag:
        return None
    if path is None:
        raise ValueError(f'{ENV} is set without --test-config: refusing to start')
    if flag != '1':
        raise ValueError(f'--test-config needs {ENV}=1: refusing to start')
    if data_dir is None:
        raise ValueError('test mode needs an explicit --data-dir: refusing to start')
    config = load(path)
    if config['m5_fixture_root'] is not None:
        private_root(config['m5_fixture_root'], data_dir)
    return TestMode(config)


def steps(value):
    if not isinstance(value, list):
        raise ValueError('steps must be a list')
    for step in value:
        kinds = [key for key in STEPS if isinstance(step, dict) and key in step]
        if (len(kinds) != 1 or set(step) - {kinds[0]} - STEPS[kinds[0]]
                or not all(isinstance(v, TYPES.get(k, object)) for k, v in step.items())):
            raise ValueError(f'invalid step {step!r}')
        if 'run' in step and (not step['run'] or not all(isinstance(a, str) for a in step['run'])):
            raise ValueError('run needs an argv list')
        if 'result' in step and step['result'] not in ('success', 'error'):
            raise ValueError('result is success or error')
        if 'usage' in step:
            usage = step['usage']
            if (set(usage) != {'basis', 'input_tokens', 'output_tokens', 'cached_input_tokens'}
                    or usage['basis'] != 'cumulative'
                    or any(type(usage[k]) is not int or usage[k] < 0
                           for k in ('input_tokens', 'output_tokens', 'cached_input_tokens'))):
                raise ValueError('invalid cumulative usage')
    return value


def script(value, name):
    if (not isinstance(value, dict) or 'steps' not in value or set(value) - {'match', 'steps', 'on_interrupt'}
            or not isinstance(value.get('match', ''), str)):
        raise ValueError(f'invalid fake script {name}')
    try:
        re.compile(value.get('match', ''))
    except re.error as exc:
        raise ValueError(f'invalid match in fake script {name}: {exc}') from None
    return {'name': name, 'match': value.get('match', ''), 'steps': steps(value['steps']),
            'on_interrupt': steps(value.get('on_interrupt', RECEIPT))}


def usage_spec(value):
    """missing/unknown report null tokens. sample reports the given counts; null stays null, never 0."""
    if not isinstance(value, dict):
        raise ValueError('usage_sample must be an object')
    kind, counts = value.get('kind'), ('input_tokens', 'output_tokens')
    if kind in ('missing', 'unknown'):
        if any(value.get(name) is not None for name in counts):
            raise ValueError('usage_sample missing has no counts')
        return {'kind': kind, 'input_tokens': None, 'output_tokens': None}
    if kind != 'sample' or any(name not in value for name in counts):
        raise ValueError('usage_sample kind must be missing, unknown or sample')
    spec = {'kind': 'sample'}
    for name in counts:
        number = value[name]
        if number is not None and (type(number) is not int or number < 0):
            raise ValueError('usage token is a nonnegative integer or null')
        spec[name] = number
    return spec


def load(path):
    """The whole file is checked up front: a typo refuses to start instead of testing less."""
    config = json.loads(Path(path).read_text(encoding='utf-8'))
    fake = config.get('fake', {}) if isinstance(config, dict) else None
    fields = {'fake', 'recovery_interval', 'faults', 'quota_exhausted', 'hold_run', 'usage_sample', 'm3', 'm3_triage', 'ms', 'm5'}
    if (not isinstance(fake, dict) or set(config) - fields
            or set(fake) - {'scripts', 'default', 'turn_timeout', 'cancel_timeout', 'supervisor_capabilities'}):
        raise ValueError('test config: unknown field')
    scripts, faults = fake.get('scripts', []), config.get('faults', [])
    # This test-only override can narrow, never enlarge, the fake's declared profile.
    profile = fake.get('supervisor_capabilities')
    if 'supervisor_capabilities' in fake:
        from .fake_event import FakeCode
        if (not isinstance(profile, list) or not profile
                or any(not isinstance(item, str) for item in profile)
                or len(set(profile)) != len(profile)
                or not set(profile) <= FakeCode.supervisor_capabilities):
            raise ValueError('invalid fake supervisor capability profile')
        profile = frozenset(profile)
    numbers = [config.get('recovery_interval', .5), fake.get('turn_timeout', 300), fake.get('cancel_timeout', 10)]
    quota, hold = config.get('quota_exhausted', []), config.get('hold_run', None)
    if (not isinstance(scripts, list) or not all(isinstance(s, dict) and 'match' in s for s in scripts)
            or not all(type(n) in (int, float) and 0 < n <= 3600 for n in numbers)
            or not isinstance(faults, list)
            or not all(isinstance(f, str) and (f == 'claude_missing' or f in CANNED or BOUNDARY.fullmatch(f))
                       for f in faults)):
        raise ValueError('test config: invalid scripts, numbers or faults')
    if not isinstance(quota, list) or not all(isinstance(item, str) and item for item in quota):
        raise ValueError('invalid quota_exhausted')
    if hold is not None and hold not in HOLD:
        raise ValueError('invalid hold_run')
    usage = config.get('usage_sample', None)
    m3 = config.get('m3', None)
    m5 = config.get('m5')
    if 'm5' in config and (not isinstance(m5, dict) or set(m5) != {'fixture_root'}
                           or not isinstance(m5['fixture_root'], str)):
        raise ValueError('invalid m5 fixture_root config')
    ms = config.get('ms')
    if ms is not None and (not isinstance(ms, dict) or set(ms) != {'fake_external_only'}
                           or ms['fake_external_only'] is not True):
        raise ValueError('invalid ms isolation config')
    triage = config.get('m3_triage')
    if triage is not None and (not isinstance(triage, dict) or set(triage) != {'category', 'urgency', 'summary'}
            or any(not isinstance(value, str) or not value for value in triage.values())
            or triage['urgency'] not in ('low', 'normal', 'high')):
        raise ValueError('invalid m3_triage')
    return {'scripts': [script(s, f'scripts[{i}]') for i, s in enumerate(scripts)],
            'default': script(fake.get('default', DEFAULT), 'default'), 'faults': faults,
            'recovery_interval': numbers[0], 'turn_timeout': numbers[1], 'cancel_timeout': numbers[2],
            'quota_exhausted': quota, 'hold_run': hold,
            'usage_sample': None if usage is None else usage_spec(usage),
            'm3': None if m3 is None else parse_config(m3), 'm3_triage': triage,
            'ms_fake_external_only': ms is not None, 'fake_supervisor_capabilities': profile,
            'm5_fixture_root': m5['fixture_root'] if m5 else None}


class Probe:
    """backend.probe. reached() runs right after a boundary's commit: an armed exit ends the
    process there (status 86); an armed pause stops turn activity from then on (dispatches wait
    in defer, connector reports in hold) while HTTP keeps answering, until clear()."""

    def __init__(self):
        self.armed, self.hits, self.hold_status, self.running = None, {}, None, threading.Event()
        self.policy_at = None
        self.dispatch_quota = None
        self.running.set()

    def held_run(self):
        """hold_run status, or None. dispatching leaves that run unstarted."""
        return self.hold_status

    def reached(self, boundary):
        self.hits[boundary] = self.hits.get(boundary, 0) + 1
        if self.armed and self.armed[0] == boundary:
            if self.armed[1] == 'exit':
                os._exit(EXIT)
            self.running.clear()

    def hold(self):
        self.running.wait()

    def defer(self, function, *args):
        if self.running.is_set():
            return False
        threading.Thread(target=lambda: (self.running.wait(), function(*args)), daemon=True).start()
        return True

    def clear(self):
        self.armed, self.hold_status = None, None
        self.policy_at = None
        self.running.set()


class Recovery:
    """A recovery cycle runs every periodic pass of the service once (M1 has one: decision
    expiry) and lists running turns without a live connector handle. It never starts, resumes
    or re-sends a turn; the product itself recovers turns only at startup."""

    def __init__(self, backend, interval):
        self.backend, self.interval = backend, interval
        self.cycles, self.busy, self.orphans = 0, False, []
        self.changed = threading.Condition()
        threading.Thread(target=self._run, name='test-recovery', daemon=True).start()

    def _run(self):
        backend = self.backend
        while not backend.closing.wait(self.interval):
            with self.changed:
                self.busy = True
            try:
                if backend.decision_ttl:
                    expire_due(backend, backend.decision_ttl)
                active = rows(backend.store, "SELECT id FROM session_turns WHERE state IN ('running','cancel_pending')")
                orphans = sorted(row['id'] for row in active if row['id'] not in live(backend))
            except Exception as exc:  # noqa: BLE001 - reported to the driver, never retried as work
                orphans = [f'error: {type(exc).__name__}']
            with self.changed:
                self.cycles, self.busy, self.orphans = self.cycles + 1, False, orphans
                self.changed.notify_all()

    def wait(self, count, timeout):
        """After `count` more complete cycles (a cycle already under way does not count)."""
        with self.changed:
            target = self.cycles + count + self.busy
            self.changed.wait_for(lambda: self.cycles >= target, timeout)
            return {'recovery_cycles': self.cycles, 'reached': self.cycles >= target, 'orphans': self.orphans}


class TestMode:
    __test__ = False  # not a unittest case

    def __init__(self, config):
        self.config, self.probe = config, Probe()
        self.probe.hold_status = config['hold_run']
        self.quota_exhausted, self.usage_sample = set(config['quota_exhausted']), config['usage_sample']
        self.backend = self.state = self.server = self.recovery = self.connector_fault = None
        self.commands, self.timeouts, self.fixtures = [], [], {}
        self.m3 = M3(self)
        self.m4 = M4(self)
        self.ms = MS(self)
        self.m5 = None

    def connectors(self, store, workspace, data_dir):
        """`fake`: the product's Claude adapter driving fake_claude.py instead of a model."""
        self.state = runtime_directory(Path(data_dir) / 'run' / 'test')
        for stale in [self.state / 'faults.json', *self.state.glob('inject-*.json')]:  # faults die with a process
            stale.unlink(missing_ok=True)
        write_private(self.state / 'fake.json', json.dumps({k: self.config[k] for k in ('scripts', 'default')}))
        from .fake_event import FakeCode
        fake = FakeCode(store, workspace, command=(sys.executable, '-I', '-B', str(FAKE), '--state', str(self.state)),
                          allowed_tools=('Bash(anpai:*)',), turn_timeout=self.config['turn_timeout'],
                          cancel_timeout=self.config['cancel_timeout'])
        fake.version = 'test-fake'
        if self.config['fake_supervisor_capabilities'] is not None:
            fake.supervisor_capabilities = self.config['fake_supervisor_capabilities']
        connectors = {'fake': fake}
        if (self.state / 'none-connectors.enabled').exists():
            from .wake_fix import none_connectors
            connectors.update(none_connectors(store))
        return connectors

    def attach(self, backend):
        """Hooks and initial faults before any request. Public routes stay the contract;
        test mode is the control socket, not a field on GET /v1/status."""
        self.backend, backend.probe = backend, self.probe
        backend.m3.set_probe(self.probe)
        self.m5 = M5Control(backend, self.config.get('m5_fixture_root'), self.state)
        if self.config['m3_triage'] is not None:
            async def triage(_data):
                return dict(self.config['m3_triage'])
            backend.intake.triage = triage
        self.commands = [(c, c.claude.command) for c in backend.connectors.values() if isinstance(c, ClaudeCode)]
        self.timeouts = [(c, c.claude.turn_timeout) for c, _command in self.commands]
        for connector in backend.connectors.values():
            if getattr(connector, '_anpai_test_wrapped', False):
                continue
            original = connector.send
            if self.config['ms_fake_external_only']:
                connector.send = lambda turn, text, original=original, connector=connector: self.ms.observe(
                    connector, original, turn, text)
            else:
                connector.send = lambda turn, text, original=original: self._before_send(original, turn, text)
            connector._anpai_test_wrapped = True
        for scenario in self.config['faults']:
            self.fault({'scenario': scenario})
        if (self.state / 'effects.enabled').exists():
            from .effect_probe import Effects
            self.m3.effects = Effects(self.m3)
            self.m3.effect_selftest = self.m3.effects.selftest()
        return self

    def prepare(self):
        # Recovery can schedule pending events immediately. Install trusted test
        # policy and fault boundaries before backend.start(), not after it.
        if not self.m3.saved:
            self.m3.bind()
            self.backend.m3.set_probe(self.probe)
            self.m4.restore()
        if self.config['ms_fake_external_only']:
            self.ms.bind()
        return self

    def start(self):
        self.prepare()
        # Only the test service owns the default observer's full lifecycle.
        self.m5.start_observing()
        self.recovery = Recovery(self.backend, self.config['recovery_interval'])
        self.server = ControlServer(self.state / 'control.sock', self.handle).start()
        return self

    def close(self):
        self.ms.release.set()
        try:
            if self.server is not None:
                self.server.close()
        finally:
            if (m5 := getattr(self, 'm5', None)) is not None:
                m5.close()

    def handle(self, request):
        op = request.get('op')
        if op == 'fault':
            return self.fault(request)
        if op == 'recovery':
            return self.recovery.wait(int(request.get('wait', 0)), float(request.get('timeout', 30)))
        if op == 'fixture':
            return {'body_ref': self.fixture(request.get('name'))}
        if op == 'status':
            return self.status()
        if op == 'm3':
            return self.m3.handle(request)
        if op == 'm4':
            return self.m4.handle(request)
        if op == 'm5':
            return self.m5.handle(request)
        if op == 'ms':
            if not self.config['ms_fake_external_only']:
                raise ValueError('MS fixture requires explicit ms.fake_external_only=true')
            return self.ms.handle(request)
        raise ValueError(f'unknown op {op!r}')

    def status(self):
        """Control-socket marker. `run/test/control.sock` existing means test mode."""
        armed = self.probe.armed
        fake = self.backend.connectors.get('fake')
        return {'test_mode': True, 'state_dir': str(self.state), 'hits': dict(self.probe.hits),
                'external_starts': list(getattr(fake, 'external_starts', [])),
                'external_inputs': list(getattr(fake, 'external_inputs', [])),
                'external_environments': list(getattr(fake, 'external_environments', [])),
                'boundary': f'{armed[1]}_at_{armed[0]}' if armed else None, 'paused': not self.probe.running.is_set(),
                'connector_fault': self.connector_fault, 'recovery_cycles': self.recovery.cycles if self.recovery else 0,
                'quota_exhausted': sorted(self.quota_exhausted), 'hold_run': self.probe.hold_status,
                'usage_sample': self.usage_sample,
                'policy_at': self.probe.policy_at.isoformat() if self.probe.policy_at else None}

    def fault(self, request):
        scenario, sid = request.get('scenario'), request.get('session_id')
        boundary = BOUNDARY.fullmatch(str(scenario))
        if scenario == 'clear':
            self.probe.clear()
            self.probe.dispatch_quota = None
            self.quota_exhausted.clear()
            self.usage_sample = None
            self.set_connector_fault(None)
            self.m3.reset()
            for path in self.state.glob('inject-*.json'):
                path.unlink(missing_ok=True)
        elif boundary:
            name = boundary[2]
            if name in M3_BOUNDARIES and name not in product_scan()['reached']:
                missing(TEXT['boundary:' + name])
            self.probe.armed = (name, boundary[1])
        elif scenario == 'hard_timeout':
            for connector, _timeout in self.timeouts:
                connector.claude.turn_timeout = .3
            self.set_connector_fault(scenario)
        elif scenario == 'claude_missing' or scenario in CANNED:
            self.set_connector_fault(scenario)
        elif scenario == 'quota_exhausted':
            bot_id = request.get('bot_id')
            if not isinstance(bot_id, str) or not bot_id:
                raise ValueError('quota_exhausted needs bot_id')
            self.quota_exhausted.add(bot_id)
        elif scenario == 'hold_run':
            if request.get('status') not in HOLD:
                raise ValueError('hold_run status must be queued, running or unknown')
            self.probe.hold_status = request['status']
        elif scenario == 'usage_sample':
            self.usage_sample = usage_spec(request)
        elif scenario in ('frontier_quota_unknown', 'frontier_quota_exhausted', 'frontier_quota_ok'):
            self.probe.dispatch_quota = {'tiers': {'frontier': scenario.removeprefix('frontier_quota_')}}
        elif scenario == 'freeze_clock':
            at = datetime.fromisoformat(request['at'])
            if at.tzinfo is None:
                raise ValueError('freeze_clock needs a timezone')
            self.probe.policy_at = at.astimezone(timezone.utc)
        elif scenario == 'lease_expiry_still_writing':
            return {**self.status(), 'lease': self.expire_lease(sid)}
        elif scenario == 'late_error_exit_zero':
            self.inject(sid, {'steps': [], 'on_interrupt': LATE})
        elif scenario == 'tool_result_text':
            self.inject(sid, {'steps': [{'tool_result': request['text']}]})
        elif scenario == 'split_secret_output':
            self.inject(sid, {'steps': [{'text': request['text'], 'split': 3}]})
        elif scenario == 'inject':
            extra = {'on_interrupt': steps(request['on_interrupt'])} if 'on_interrupt' in request else {}
            self.inject(sid, {'steps': steps(request.get('steps', [])), **extra})
        else:
            raise ValueError(f'unknown scenario {scenario!r}')
        return self.status()

    def _before_send(self, original, turn, text):
        """Runs only in test mode, on the connector object this process registered."""
        if turn.session['bot_id'] in self.quota_exhausted:
            turn.finish('failed', {'code': 'QUOTA_EXHAUSTED'})
            return None
        spec = self.usage_sample
        if spec is not None:
            report = turn.event

            def event(kind, payload, report=report, spec=spec):
                if kind == 'usage':
                    payload = {'basis': 'delta', 'input_tokens': spec['input_tokens'], 'output_tokens': spec['output_tokens'],
                               'context_used': payload.get('context_used'), 'context_size': payload.get('context_size')}
                return report(kind, payload)

            turn.event = event
        return original(turn, text)

    def set_connector_fault(self, scenario):
        """claude_missing: every Claude-adapter connector spawns a path that does not exist.
        Canned faults: each new fake turn runs that script instead of its own.
        hard_timeout keeps the shortened turn timeout; every other fault restores it."""
        if scenario != 'hard_timeout':
            for connector, timeout in self.timeouts:
                connector.claude.turn_timeout = timeout
        self.connector_fault = scenario
        missing = (str(self.state / 'missing-claude'),)
        for connector, command in self.commands:
            connector.claude.command = missing if scenario == 'claude_missing' else command
        path = self.state / 'faults.json'
        if scenario in CANNED:
            write_private(path, json.dumps({'name': scenario, 'steps': CANNED[scenario], 'on_interrupt': RECEIPT}))
        else:
            path.unlink(missing_ok=True)

    def inject(self, sid, payload):
        """Steps for the session's running fake CLI; it takes them at its next safe point."""
        store = self.backend.store
        session = store.get_session(sid)
        if session['cli'] != 'fake' or not rows(
                store, "SELECT 1 FROM session_turns WHERE session_id=? AND state IN ('running','cancel_pending')", sid):
            raise ValueError('no running fake turn in this session')
        path = self.state / f'inject-{session["cli_session_id"]}.json'
        if path.exists():
            raise ValueError('the previous injection is not taken yet')
        write_private(path, json.dumps(payload, ensure_ascii=False))

    def expire_lease(self, sid):
        """The current lease ends now, as if 30 s passed unrenewed; a running turn keeps writing."""
        store = self.backend.store
        resource = store.lease_status(sid)['resource_id']
        held = rows(store, 'SELECT lease_id, generation FROM input_leases WHERE resource_id=?', resource)
        if not held:
            raise ValueError('the session has no lease')
        try:
            store.renew_lease(resource, held[0]['lease_id'], held[0]['generation'], now(-1))
        except StoreError:  # already expired
            pass
        return lease_view(store, sid)

    def fixture(self, name):
        """foreign_content: owned by and granted to a second registered principal, never the
        window's. symlink_content: the window's own content whose stored file became a symlink to
        an identical file outside data/content. Every read or reference must be refused."""
        if name not in self.fixtures:
            backend, store = self.backend, self.backend.store
            text = f'{name} fixture {secrets.token_hex(16)}\n'
            if name == 'foreign_content':
                with atomic(store):
                    if not rows(store, 'SELECT 1 FROM principals WHERE id=?', FOREIGN):
                        store.register_principal(FOREIGN, 'bot', 'session')
                    ref = save_text(backend, text, FOREIGN)
                    store.grant_content(ref['sha256'], FOREIGN)
            elif name == 'symlink_content':
                ref = save_text(backend, text, LOCAL)
                outside, link = self.state / f'outside-{ref["sha256"]}.txt', backend.data_dir / ref['path']
                write_private(outside, text)
                os.symlink(outside, link.with_name(link.name + '.link'))
                os.replace(link.with_name(link.name + '.link'), link)
            else:
                raise ValueError(f'unknown fixture {name!r}')
            self.fixtures[name] = ref
        return self.fixtures[name]
