"""MS acceptance observations and stimuli; only loaded in explicit test mode.

Unsupported product hooks fail closed. No public route or production behavior is added.
"""
import ast
import hashlib
import json
import os
import subprocess
import secrets
import threading
import time
from pathlib import Path

from core.backend.events import rows
from core.store import StoreError
from .m3fix import missing
from .fake_claude import write_private


POPEN = subprocess.Popen
BOUNDARIES = {'inbox_before_start', 'inbox_input_started', 'handoff_inbox_committed'}


class MS:
    def __init__(self, mode):
        self.tm = mode
        self.lock = threading.RLock()
        self.local = threading.local()
        self.observation_error = False
        self.fail_observation_write = False
        self.armed = None
        self.hits = {}
        self.release = threading.Event()
        self.release.set()
        self.bound = False
        self.candidate = None
        self.candidate_hits = []
        self.run_fault_armed = False
        self.run_fault_hits = []  # (turn id, actual Popen pid)

    def failed_observation(self):
        self.observation_error = True
        try:
            write_private(self.tm.state / 'ms-observation-failed', 'observation unavailable')
        except OSError:
            pass

    def marker(self, event, turn_id, observation_id, pid=None):
        record = {'event': event, 'turn_id': turn_id, 'observation_id': observation_id, 'pid': pid}
        with self.lock:
            try:
                if self.fail_observation_write:
                    raise OSError('synthetic observation failure')
                fd = os.open(self.tm.state / 'audit.jsonl', os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                try:
                    raw = (json.dumps(record) + '\n').encode()
                    if os.write(fd, raw) != len(raw):
                        raise OSError('short audit write')
                finally:
                    os.close(fd)
                return True
            except OSError:
                self.failed_observation()
                return False

    def save_record(self, record):
        # One file per observed send, not per Turn. No plaintext goes outside
        # this synthetic service's 0700 runtime; atomic files have mode 0600.
        try:
            if self.fail_observation_write:
                raise OSError('synthetic observation failure')
            write_private(self.tm.state / ('ms-launch-' + record['observation_id'] + '.json'),
                          json.dumps(record, ensure_ascii=False))
            return True
        except OSError:
            self.failed_observation()
            return False

    def audit(self):
        try:
            return [json.loads(line) for line in (self.tm.state / 'audit.jsonl').read_text(encoding='utf-8').splitlines()]
        except FileNotFoundError:
            return []
        except (OSError, ValueError) as exc:
            raise ValueError('synthetic launch audit unreadable') from exc

    def bind(self):
        if self.bound:
            return
        self.bound = True
        previous = self.tm.probe.reached

        def reached(name, *args, **scope):
            previous(name, *args)
            with self.lock:
                armed = self.armed
                matched = bool(armed and name == armed['boundary'] and
                               all(scope.get(k) == v for k, v in armed['scope'].items()))
                if matched:
                    self.hits[name] = self.hits.get(name, 0) + 1
                    self.release.clear()
            if matched:
                self.release.wait()
        self.tm.probe.reached = reached
        connector = self.tm.backend.connectors.get('fake')
        if connector is not None:
            fixture = self
            class ObservedInputs(list):
                def append(self, value):
                    record = getattr(fixture.local, 'event_record', None)
                    # All event starts and observed stops share this lock. The
                    # marker is written only after the fake consumed its input.
                    with fixture.lock:
                        super().append(value)
                        if record is not None:
                            record['_started'] = fixture.marker(
                                'ms_event_start', record['turn_id'], record['observation_id'])
            connector.external_inputs = ObservedInputs(connector.external_inputs)
        if self.tm.config.get('ms_fake_external_only'):
            # Guard the real external intake path before connector.start. Retain
            # a second fail-closed guard on Claude's absolute-path resolver.
            work = self.tm.backend.m3.work
            isolation = work.isolation
            def fake_only(bot):
                specs = bot.get('definition', {}).get('executors', [])
                return isolation(bot) if specs and specs[0].get('cli') == 'fake' else 'none'
            work.isolation = fake_only
            from core.connectors import claude
            def refuse_absolute_external():
                raise RuntimeError('MS test mode refuses non-fake external CLI')
            claude.claude_executable = refuse_absolute_external

    def observe(self, connector, original, turn, text):
        if turn.session.get('cli') != 'fake':
            if self.tm.config.get('ms_fake_external_only') and turn.session.get('origin') == 'event':
                return turn.finish('failed', {'code': 'EXTERNAL_ISOLATION_UNAVAILABLE'})
            return self.tm._before_send(original, turn, text)
        message = getattr(turn, 'message', None) or {}
        record = {'observation_id': secrets.token_hex(16), 'session_id': turn.session['id'], 'turn_id': turn.id,
                  'event_id': getattr(turn, 'event_id', None), 'bot_id': turn.session['bot_id'],
                  'bot_version': turn.session.get('bot_version'), 'message_id': message.get('mid'),
                  'input_text': text, 'brief_sha256': self.brief_hash(connector, turn, text),
                  '_hash': hashlib.sha256(text.encode('utf-8')).hexdigest(), '_status': 'pending'}
        is_event = turn.session.get('origin') == 'event'

        def send(actual_turn, actual_text):
            self.save_record(record)  # an I/O failure cannot prevent the real product path
            if is_event:
                finish = actual_turn.finish
                def observed_finish(*args, **kwargs):
                    result = finish(*args, **kwargs)
                    if actual_turn.closed and not record.get('_ended'):
                        record['_ended'] = self.marker('ms_stopped', actual_turn.id, record['observation_id'])
                    return result
                actual_turn.finish = observed_finish
                self.local.event_record = record
                try:
                    result = original(actual_turn, actual_text)
                finally:
                    self.local.event_record = None
                record['_status'] = 'started' if record.get('_started') else 'unconfirmed'
                self.save_record(record)
                return result
            environment = actual_turn.environment
            actual_turn.environment = lambda: {**environment(), 'ANPAI_MS_TURN_ID': actual_turn.id,
                                               'ANPAI_MS_OBSERVATION_ID': record['observation_id']}
            previous_record = getattr(self.local, 'process_record', None)
            self.local.process_record = record
            try:
                result = original(actual_turn, actual_text)
            finally:
                self.local.process_record = previous_record
                actual_turn.environment = environment
            native = connector.sessions.get(actual_turn.session['id'])
            handle = getattr(native, 'turn', None)
            process = getattr(handle, 'process', None)
            if handle is not None and handle.id == actual_turn.id and isinstance(process, POPEN):
                record['_pid'] = process.pid
                record['_status'] = 'spawned'
                self.save_record(record)
                def stopped():
                    handle.drained.wait()
                    if not handle.stopped:
                        return
                    while not self.tm.backend.closing.is_set():
                        try:
                            state = self.tm.backend.store.get_turn(actual_turn.id)['state']
                        except Exception:
                            return
                        if state in ('succeeded', 'failed', 'interrupted', 'unknown'):
                            try:
                                events = self.audit()
                            except ValueError:
                                self.failed_observation()
                                return
                            # The scripted fake emits this marker before every OS
                            # process/fork/exec. With any such attempt, root exit
                            # alone cannot prove that descendants have stopped.
                            observed = [e for e in events if e.get('observation_id') == record['observation_id']
                                        and e.get('pid') == process.pid]
                            if (not any(e.get('event') == 'ms_no_child_process_attempt' for e in observed)
                                    or any(e.get('event') == 'ms_child_process_attempt' for e in observed)):
                                return
                            self.marker('ms_stopped', actual_turn.id, record['observation_id'], process.pid)
                            return
                        self.tm.backend.closing.wait(.01)
                threading.Thread(target=stopped, name='ms-observe-stop', daemon=True).start()
            else:
                record['_status'] = 'unconfirmed'
                self.save_record(record)
            return result
        return self.tm._before_send(send, turn, text)

    def brief_hash(self, connector, turn, text):
        # The file alone proves nothing: report a digest only when those bytes actually
        # appear in the text handed to the connector, for the same frozen bot version.
        try:
            get_bot = getattr(self, '_get_bot', self.tm.backend.store.get_bot)
            bot = get_bot(turn.session['bot_id'])
            if bot['version'] != turn.session.get('bot_version'):
                return None
            path = (connector.workspace / bot['definition']['brief']).resolve()
            if not path.is_relative_to(connector.workspace) or not path.is_file():
                return None
            content = path.read_text(encoding='utf-8')
            if not content or content not in text:
                return None
            return hashlib.sha256(content.encode('utf-8')).hexdigest()
        except (OSError, ValueError, KeyError, TypeError, StoreError):
            return None

    def launches(self, request):
        if self.observation_error or (self.tm.state / 'ms-observation-failed').exists():
            raise ValueError('synthetic launch observation failed')
        try:
            with os.scandir(self.tm.state) as entries:
                paths = [self.tm.state / entry.name for entry in entries
                         if entry.name.startswith('ms-launch-') and entry.name.endswith('.json')]
            records = [json.loads(path.read_text(encoding='utf-8')) for path in paths]
            for path, record in zip(paths, records):
                if (not isinstance(record, dict) or not isinstance(record.get('observation_id'), str)
                        or path.name != 'ms-launch-' + record['observation_id'] + '.json'
                        or not {'turn_id', 'session_id', 'event_id', 'bot_id', 'input_text', '_hash', '_status'} <= record.keys()):
                    raise ValueError('invalid synthetic launch record')
        except (OSError, ValueError, TypeError) as exc:
            raise ValueError('synthetic launch records unreadable') from exc
        # A subprocess may be spawned just before its start audit is flushed.
        deadline = time.monotonic() + 3
        while True:
            events = self.audit()
            starts = [e for e in events if e.get('event') in ('start', 'ms_event_start') and e.get('observation_id')]
            actual_ids = {e['observation_id'] for e in starts}
            if all(record['observation_id'] in actual_ids for record in records) or time.monotonic() >= deadline:
                break
            time.sleep(.02)
        by_id = {record['observation_id']: record for record in records}
        if len(by_id) != len(records) or any(e['observation_id'] not in by_id for e in starts):
            raise ValueError('synthetic launch audit lacks its observation record')
        if any(record['observation_id'] not in actual_ids for record in records):
            raise ValueError('synthetic launch start is unconfirmed')
        result = []
        for sequence, event in enumerate(events, 1):
            if event.get('event') not in ('start', 'ms_event_start') or not event.get('observation_id'):
                continue
            record = by_id[event['observation_id']]
            if event.get('turn_id') != record['turn_id']:
                raise ValueError('synthetic start turn mismatch')
            if event['event'] == 'start' and event.get('prompt_sha256') != record['_hash']:
                raise ValueError('synthetic start input mismatch')
            if any(key in request and request[key] != record[key] for key in ('session_id', 'turn_id', 'event_id')):
                continue
            duplicates = sum(e['observation_id'] == event['observation_id'] for e in starts)
            stop = next((idx for idx, e in enumerate(events, 1)
                         if idx > sequence and e.get('event') == 'ms_stopped'
                         and e.get('observation_id') == event['observation_id']
                         and e.get('turn_id') == event['turn_id'] and e.get('pid') == event.get('pid')), None)
            result.append({**{k: v for k, v in record.items() if not k.startswith('_')},
                           'started_seq': sequence, 'ended_seq': stop if duplicates == 1 else None})
        return {'items': result}

    @staticmethod
    def boundary_calls(boundary):
        """Only real calls in product code count, never comments or test shims."""
        matches = []
        root = Path(__file__).resolve().parents[1]
        for path in root.rglob('*.py'):
            if 'testing' in path.parts:
                continue
            for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
                if not isinstance(node, ast.Call):
                    continue
                name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, 'id', '')
                if name not in ('reached', '_reached', '_checkpoint', '_boundary'):
                    continue
                if any(isinstance(arg, ast.Constant) and arg.value == boundary for arg in node.args):
                    matches.append({kw.arg for kw in node.keywords if kw.arg})
        return matches

    def fault(self, request):
        action = request.get('action')
        if action == 'clear':
            with self.lock:
                self.armed = None
                self.release.set()
            return {'armed': None, 'hits': dict(self.hits)}
        if action == 'status':
            with self.lock:
                return {'armed': self.armed['boundary'] if self.armed else None, 'hits': dict(self.hits)}
        if action != 'arm' or request.get('boundary') not in BOUNDARIES:
            raise ValueError('invalid MS fault')
        boundary = request['boundary']
        scope = {k: v for k, v in request.items() if k not in ('op', 'cmd', 'action', 'boundary')}
        calls = self.boundary_calls(boundary)
        if not calls or not any(set(scope) <= keys for keys in calls):
            missing('可按范围命中的实际提交挂点 ' + boundary)
        with self.lock:
            self.armed = {'boundary': boundary, 'scope': scope}
            self.hits.pop(boundary, None)
        return {'armed': boundary}

    def proof(self, request):
        use = request.get('use')
        if use not in ('issue', 'issue_resume', 'issue_inbox_resume', 'issue_run_resolution'):
            raise ValueError('invalid proof purpose')
        authority = self.tm.backend.proof_authority
        method = getattr(authority, use, None)
        if not callable(method):
            missing('ProofAuthority.' + use)
        fields = {k: v for k, v in request.items() if k not in ('op', 'cmd', 'use')}
        # This peer only exists inside the isolated test-mode process. Signing and
        # eventual single-use consumption still use the actual product authority.
        return method(b'anpai-ms-synthetic-peer', secrets.token_hex(16), **fields)

    def candidate_fault(self, request):
        action = request.get('action', 'arm')
        if action == 'status':
            return {'armed_for': self.candidate, 'hits': list(self.candidate_hits)}
        if action == 'clear':
            self.candidate = None
            return {'armed_for': None, 'hits': list(self.candidate_hits)}
        if action != 'arm' or request.get('reason') != 'unavailable_definition':
            raise ValueError('invalid candidate fault')
        bot_id = request.get('bot_id')
        store = self.tm.backend.store
        original = getattr(self, '_get_bot', None) or store.get_bot
        original(bot_id)
        if not hasattr(self, '_get_bot'):
            from core.backend import dispatching
            self._get_bot, self._candidates = original, dispatching._candidates
            def candidates(backend, *args, **kwargs):
                if backend is not self.tm.backend:
                    return self._candidates(backend, *args, **kwargs)
                previous = getattr(self.local, 'candidate_path', False)
                self.local.candidate_path = True
                try:
                    return self._candidates(backend, *args, **kwargs)
                finally:
                    self.local.candidate_path = previous
            def get_bot(requested, *args, **kwargs):
                if requested == self.candidate and getattr(self.local, 'candidate_path', False):
                    with self.lock:
                        self.candidate_hits.append(requested)
                    raise StoreError('UNAVAILABLE', 'synthetic candidate definition unavailable')
                return self._get_bot(requested, *args, **kwargs)
            dispatching._candidates = candidates
            store.get_bot = get_bot
        with self.lock:
            self.candidate_hits.clear()
            self.candidate = bot_id
        return {'armed_for': bot_id}

    def run_fault(self, request):
        if request.get('action') == 'hits':
            events = self.audit()
            with self.lock:
                pending = set(self.run_fault_hits)
            return {'run_ids': [e['turn_id'] for e in events if e.get('event') == 'start'
                    and (e.get('turn_id'), e.get('pid'), e.get('observation_id')) in pending]}
        if request.get('action') == 'clear':
            self.run_fault_armed = False
            return {'armed': False}
        if request.get('mode') != 'startup_identity_unavailable':
            raise ValueError('invalid run fault')
        if not hasattr(self, '_record_process'):
            from core.connectors import service
            self._record_process = service.record_process
            def record_process(backend, turn_id, process):
                record = getattr(self.local, 'process_record', None)
                if (self.run_fault_armed and backend is self.tm.backend and record and record['turn_id'] == turn_id
                        and isinstance(process, POPEN) and type(process.pid) is int and process.pid > 0
                        and rows(backend.store, 'SELECT id FROM runs WHERE id=?', turn_id)):
                    with self.lock:
                        self.run_fault_hits.append((turn_id, process.pid, record['observation_id']))
                    return False
                return self._record_process(backend, turn_id, process)
            service.record_process = record_process
        self.run_fault_armed = True
        self.run_fault_hits.clear()
        return {'armed': True}

    def result_input(self, request):
        sid, payload = request.get('session_id'), request.get('payload')
        if not isinstance(payload, dict):
            raise ValueError('result payload must be an object')
        usage = payload.get('usage')
        if usage is not None:
            if not isinstance(usage, dict) or set(usage) != {'basis', 'input_tokens', 'output_tokens', 'cached_input_tokens'}:
                raise ValueError('invalid synthetic usage')
            if usage['basis'] != 'cumulative' or any(type(usage[k]) is not int or usage[k] < 0
                    for k in ('input_tokens', 'output_tokens', 'cached_input_tokens')):
                raise ValueError('invalid cumulative sample')
        native = self.tm.backend.store.get_session(sid)['cli_session_id']
        audit = self.tm.state / 'audit.jsonl'
        injection_id = secrets.token_hex(16)
        def consumed():
            try:
                return any((x := json.loads(line)).get('native_id') == native
                           and x.get('event') == 'inject' and x.get('inject_id') == injection_id
                           for line in audit.read_text(encoding='utf-8').splitlines())
            except FileNotFoundError:
                return False
        result = {'result': 'success'}
        if usage is not None:
            result['usage'] = usage
        self.tm.inject(sid, {'inject_id': injection_id, 'steps': [
            {'text': json.dumps(payload, ensure_ascii=False) + '\n'}, result, {'exit': 0}]})
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if consumed():
                return {'accepted': True}
            time.sleep(.02)
        raise ValueError('fake connector did not consume the injected result')

    def handle(self, request):
        command = request.get('cmd')
        if command == 'launches':
            return self.launches(request)
        if command == 'observation_fault':
            if request.get('action') != 'arm':
                raise ValueError('invalid observation fault')
            self.fail_observation_write = True
            return {'armed': True}
        if command == 'fault':
            return self.fault(request)
        if command == 'proof':
            return self.proof(request)
        if command == 'candidate_fault':
            return self.candidate_fault(request)
        if command == 'run_fault':
            return self.run_fault(request)
        if command == 'result_input':
            return self.result_input(request)
        missing_entries = {
            'decision_clock': '按单个决定前进的产品时钟',
            'supervisor_capability': '主管限权能力产品闸门',
            'tools': '主管及外部会话的真实工具调用闸门',
            'outcome': 'Run 后台结果持久投影',
            'lease_provenance': 'Run 内部租约来源持久记录',
        }
        if command in missing_entries:
            missing(missing_entries[command])
        raise ValueError('unknown MS control command')
