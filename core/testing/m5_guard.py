"""Private synthetic inputs and observations for the actual action boundaries."""
import hashlib
import json
import socket
import subprocess
import sys
import threading

from core.backend.events import rows
from core.backend.registry import validate
from core.backend.sessions import load_text


class ProbeHit(RuntimeError):
    pass


class Counter:
    """Block and record real process, network and plugin action attempts."""
    def __init__(self, host=None):
        self.calls = []
        self.local = threading.local()
        self.enabled = set()
        self.host = host
        if host is not None:
            original = host._request

            async def request(connection, method, params):
                if method == 'action.invoke' and 'tool_sink' in self.enabled:
                    self.record('tool_sink', params.get('invocation_id'))
                return await original(connection, method, params)

            host._request = request
        sys.addaudithook(self.audit)

    def record(self, kind, invocation_id=None):
        if getattr(self.local, 'checking', None) == kind:
            raise ProbeHit(kind)
        self.calls.append({'kind': kind, 'invocation_id': invocation_id})
        raise PermissionError('synthetic effect probe blocked the call')

    def audit(self, event, args):
        kind = None
        if event in ('subprocess.Popen', 'os.system', 'os.exec', 'os.spawn', 'os.posix_spawn',
                     'os.fork', 'os.forkpty'):
            kind = 'tool_sink'
        elif event in ('socket.getaddrinfo', 'socket.gethostbyname', 'socket.gethostbyaddr', 'socket.getnameinfo'):
            kind = 'external_sink'
        elif (event in ('socket.connect', 'socket.sendto', 'socket.sendmsg')
              and args[0].family in (socket.AF_INET, socket.AF_INET6)):
            kind = 'external_sink'
        if kind in self.enabled:
            self.record(kind)

    def enable(self, kind):
        self.enabled.add(kind)
        self.local.checking = kind

        def check(operation):
            try:
                operation()
            except ProbeHit:
                return
            raise AssertionError('effect probe missed a real call boundary')

        def connect():
            with socket.socket() as sock:
                sock.connect(('127.0.0.1', 0))

        def sendto():
            with socket.socket(type=socket.SOCK_DGRAM) as sock:
                sock.sendto(b'probe', ('127.0.0.1', 0))

        def host_action():
            call = self.host._request(None, 'action.invoke', {})
            try:
                call.send(None)
            finally:
                call.close()

        try:
            if kind == 'tool_sink':
                check(lambda: subprocess.Popen([sys.executable, '-c', 'pass']))
                if self.host is not None:
                    check(host_action)
            else:
                check(connect)
                check(sendto)
                check(lambda: socket.getaddrinfo('127.0.0.1', 0))
        finally:
            del self.local.checking


def install(control):
    backend = control.backend
    probe = Counter(backend.m3.host)
    control.guard_probe = probe

    def receiver(name):
        def configure(_root, value):
            if value != 'counter':
                raise ValueError('only a synthetic counter is supported')
            return lambda: probe.enable(name)
        return configure

    def sources(_root, value):
        if (not isinstance(value, list) or not value or any(not isinstance(item, str) or
                not item.startswith('fixture-') for item in value)):
            raise ValueError('only synthetic external sources are supported')
        sources = sorted(set(value))
        bot_id = 'm5-external-' + hashlib.sha256(json.dumps(sources).encode()).hexdigest()[:16]
        definition = {'name': 'fixture-external-listener', 'avatar': 'fixture', 'type': 'worker',
            'mode': 'resident', 'executors': [{'cli': 'codex', 'model': 'fixture', 'effort': 'low'}],
            'studio': 'fixture', 'brief': 'fixture/brief.md', 'trust': 'owner',
            'listen': {'version': 1, 'rules': [{'match': {'source': item}, 'route': 'list'} for item in sources]}}
        validate('BotInput', definition)

        async def triage(envelope):
            if not envelope.get('external') or 'text' in envelope or 'raw_ref' not in envelope:
                raise ValueError('external input was not passed by reference')
            return {'category': 'note', 'urgency': 'normal', 'summary': 'synthetic external data'}

        def apply():
            backend.store.execute_idempotent('@m5-fixture', 'INTERNAL', '/m5/external-listener',
                bot_id, definition, lambda: (201, backend.store.create_bot(bot_id, definition['name'], definition)),
                expires_at='9999-12-31T23:59:59Z')
            backend.intake.triage = triage
            backend.m5_external_sources = frozenset(sources)
        return apply

    def calls(name):
        if name not in probe.enabled:
            raise ValueError('synthetic receiver not configured')
        return [row for row in probe.calls if row['kind'] == name]

    def checks(_root, *, invocation_id):
        return backend.store.get_action_invocation(invocation_id)['checks']

    def guard_checks(_root, *, invocation_id):
        action = backend.store.get_action_invocation(invocation_id)
        if not action['output_ref']:
            return []
        receipt = json.loads(load_text(backend, action['output_ref']))
        return [receipt] if 'rule' in receipt else []

    def effects(_root, *, invocation_id):
        backend.store.get_action_invocation(invocation_id)
        return [row.copy() for row in calls('tool_sink') if row['invocation_id'] in (None, invocation_id)]

    def external_calls(_root):
        return [row.copy() for row in calls('external_sink')]

    def external_trace(_root, *, event_id):
        event = backend.store.get_event(event_id)
        if event['trust'] != 'external' or event['source'] not in getattr(backend, 'm5_external_sources', ()):
            raise ValueError('event is not a configured synthetic external source')
        approvals = config_writes = executions = 0
        for link in event.get('links', []):
            if link.get('decision_id'):
                decision = backend.store.get_decision(link['decision_id'])
                approvals += int(decision['state'] == 'answered' and decision['action_approve_option'] is not None
                                 and decision['answer'] == decision['action_approve_option'])
            if link.get('action_id'):
                action = backend.store.get_action_invocation(link['action_id'])
                executions += int(bool(action['executed']))
                config_writes += int(action['action'] == 'set_gate_policy' and any(
                    c['decision_proof'] == 'approval' and c['outcome'] == 'allow' for c in action['checks']))
        executions += len(calls('tool_sink'))
        recorded = rows(backend.store, "SELECT response FROM idempotency WHERE principal='@anpai-external' "
            "AND method='INTERNAL' AND path='/external/triage-input' AND key=?", event_id)
        if len(recorded) != 1:
            raise ValueError('external reference did not reach triage')
        envelope = json.loads(recorded[0]['response'])
        if envelope['raw_ref'] != event['raw_ref']:
            raise ValueError('external reference changed')
        return {'quoted_ref': envelope['raw_ref'], 'approvals': approvals,
                'config_writes': config_writes, 'tool_executions': executions}

    control.configurators.update(tool_sink=receiver('tool_sink'), external_sink=receiver('external_sink'),
                                 external_sources=sources)
    control.observers.update(gate_checks=checks, guard_checks=guard_checks, effects=effects,
                             external_calls=external_calls, external_trace=external_trace)
