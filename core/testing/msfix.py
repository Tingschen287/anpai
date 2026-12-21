"""MS acceptance observations and stimuli; only loaded in explicit test mode.

Unsupported product hooks fail closed. No public route or production behavior is added.
"""
import ast
import builtins
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import http.client
import io
import json
import os
import socket
import subprocess
import secrets
import threading
import time
from pathlib import Path
from unittest.mock import patch

from core.api import APIError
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
        self.scoped_boundaries = set()
        self.handoff_gate_mid = None
        self.handoff_gate_item_id = None
        self.decision_offsets = {}
        self.candidate = None
        self.candidate_hits = []
        self.capability_fault = None
        self.capability_hits = []
        self.run_fault_armed = False
        self.run_fault_hits = []  # (turn id, actual Popen pid)

    def failed_observation(self):
        self.observation_error = True
        try:
            write_private(self.tm.state / 'ms-observation-failed', 'observation unavailable')
        except OSError:
            pass

    def marker(self, event, turn_id, observation_id, pid=None, native_id=None):
        record = {'event': event, 'turn_id': turn_id, 'observation_id': observation_id,
                  'pid': pid, 'native_id': native_id}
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
            actual = (getattr(self.local, 'handoff_scope', None) if name == 'handoff_inbox_committed'
                      else getattr(self.local, 'boundary_scope', None)) or {}
            actual = {**actual, **scope}
            gate = None
            if name == 'handoff_inbox_committed':
                # Hold store -> MS in that order through verification and gate
                # publication. A joined outer transaction has not committed and
                # must not be counted as the durable boundary.
                store = self.tm.backend.store
                with store._lock:
                    committed = not store._conn.in_transaction
                    found = []
                    if committed and all(actual.get(k) for k in ('run_id', 'handoff_mid', 'item_id', 'recipient')):
                        try:
                            found = rows(store, 'SELECT i.id FROM inbox_items i JOIN messages m ON m.mid=i.source_id '
                                'JOIN runs r ON r.id=? WHERE i.id=? AND i.source_kind=? AND i.source_id=? '
                                'AND i.recipient_bot_id=? AND m.thread=r.task_id AND m."from"=r.executor '
                                'AND m."to"=i.recipient_bot_id', actual['run_id'], actual['item_id'],
                                'handoff', actual['handoff_mid'], actual['recipient'])
                        except Exception:
                            found = []
                    with self.lock:
                        armed = self.armed
                        matched = bool(armed and name == armed['boundary'] and len(found) == 1 and
                                       all(actual.get(k) == v for k, v in armed['scope'].items()))
                        previous(name, *args)
                        if matched:
                            self.handoff_gate_mid = actual['handoff_mid']
                            self.handoff_gate_item_id = actual['item_id']
                            self.hits[name] = self.hits.get(name, 0) + 1
                self.local.handoff_scope = None
                return
            with self.lock:
                armed = self.armed
                matched = bool(armed and name == armed['boundary'] and
                               all(actual.get(k) == v for k, v in armed['scope'].items()))
                previous(name, *args)
                if matched:
                    self.hits[name] = self.hits.get(name, 0) + 1
                    gate = self.release
            # These hooks run outside the store lock. The handoff hook above
            # only publishes the gate; its later _launch waits outside the lock.
            if gate is not None:
                gate.wait()
        self.tm.probe.reached = reached

        inbox = getattr(self.tm.backend, 'inbox', None)
        ledger = getattr(inbox, 'ledger', None)
        if inbox is not None and ledger is not None:
            launch, receipt, handoff = inbox._launch, inbox.receipt, ledger.handoff
            def scoped_launch(item, intent):
                prior = getattr(self.local, 'boundary_scope', None)
                self.local.boundary_scope = {'source_id': item.get('source_id')}
                try:
                    with self.lock:
                        gate = (self.release if item.get('source_kind') == 'handoff'
                                and item.get('source_id') == self.handoff_gate_mid
                                and item.get('id') == self.handoff_gate_item_id else None)
                    if gate is not None:
                        gate.wait()  # _launch starts on a dedicated worker outside the store lock
                    return launch(item, intent)
                finally:
                    self.local.boundary_scope = prior
            def scoped_receipt(turn):
                prior = getattr(self.local, 'boundary_scope', None)
                try:
                    match = rows(self.tm.backend.store, 'SELECT source_id FROM inbox_items WHERE id=?',
                                 turn.inbox_item_id)
                    self.local.boundary_scope = {'source_id': match[0]['source_id']} if len(match) == 1 else {}
                except Exception:
                    self.local.boundary_scope = {}
                try:
                    return receipt(turn)
                finally:
                    self.local.boundary_scope = prior
            def scoped_handoff(run_id, message, state):
                self.local.handoff_scope = None
                result = handoff(run_id, message, state)
                if result:
                    try:
                        item = ledger.find(message.get('to'), 'handoff', message.get('mid'))
                    except Exception:
                        item = None
                    if item:
                        self.local.handoff_scope = {'run_id': run_id, 'handoff_mid': message.get('mid'),
                                                    'item_id': item['id'], 'recipient': item['recipient_bot_id']}
                return result
            inbox._launch, inbox.receipt, ledger.handoff = scoped_launch, scoped_receipt, scoped_handoff
            self.scoped_boundaries = set(BOUNDARIES)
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
                                'ms_event_start', record['turn_id'], record['observation_id'],
                                native_id=record['native_id'])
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
                  'native_id': turn.session.get('cli_session_id'),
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
                        record['_ended'] = self.marker('ms_stopped', actual_turn.id, record['observation_id'],
                                                       native_id=record['native_id'])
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
            if record['native_id']:
                write_private(self.tm.state / ('ms-context-' + record['native_id'] + '.json'),
                              json.dumps({'turn_id': actual_turn.id,
                                          'observation_id': record['observation_id']}))
            previous_record = getattr(self.local, 'process_record', None)
            self.local.process_record = record
            try:
                result = original(actual_turn, actual_text)
            finally:
                self.local.process_record = previous_record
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
                            self.marker('ms_stopped', actual_turn.id, record['observation_id'], process.pid,
                                        native_id=record['native_id'])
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
                self.handoff_gate_mid = None
                self.handoff_gate_item_id = None
                self.release.set()
            return {'armed': None, 'hits': dict(self.hits)}
        if action == 'status':
            with self.lock:
                return {'armed': self.armed['boundary'] if self.armed else None, 'hits': dict(self.hits)}
        if action != 'arm' or request.get('boundary') not in BOUNDARIES:
            raise ValueError('invalid MS fault')
        boundary = request['boundary']
        scope = {k: v for k, v in request.items() if k not in ('op', 'cmd', 'action', 'boundary')}
        expected = {'run_id'} if boundary == 'handoff_inbox_committed' else {'source_id'}
        if set(scope) != expected or any(not isinstance(v, str) or not v for v in scope.values()):
            raise ValueError('invalid MS fault scope')
        if boundary not in self.scoped_boundaries or not self.boundary_calls(boundary):
            missing('可按范围命中的实际提交挂点 ' + boundary)
        with self.lock:
            if self.armed is not None or self.tm.probe.armed is not None:
                raise ValueError('another fault is armed')
            # A fresh event keeps an immediately rearmed gate from trapping a
            # worker released by the previous clear.
            self.release = threading.Event()
            self.handoff_gate_mid = None
            self.handoff_gate_item_id = None
            self.armed = {'boundary': boundary, 'scope': scope}
            self.hits.pop(boundary, None)
        return {'armed': boundary}

    def decision_clock(self, request):
        """Advance one open decision's virtual age, without modifying its ledger."""
        decision_id, seconds = request.get('decision_id'), request.get('advance_seconds')
        if (not isinstance(decision_id, str) or not decision_id or type(seconds) is not int
                or seconds < 0 or seconds > 100 * 366 * 86400):
            raise ValueError('invalid decision clock advance')
        from core.backend import decisions
        backend, store = self.tm.backend, self.tm.backend.store
        with store._lock:
            decision = store.get_decision(decision_id)
            if decision['state'] != 'open':
                raise ValueError('decision clock requires an open decision')
            origin = rows(store, "SELECT created_at FROM idempotency WHERE principal=? AND method=? "
                          "AND path=? AND key=?", '@anpai-decisions', 'INTERNAL', '/decisions/origin', decision_id)
            if len(origin) != 1:
                raise ValueError('decision origin time unavailable')
            created = datetime.fromisoformat(origin[0]['created_at'].replace('Z', '+00:00'))
            with self.lock:
                if not hasattr(self, '_decision_rows'):
                    self._decision_rows = decisions.rows
                    def virtual_rows(actual_store, sql, *args):
                        result = self._decision_rows(actual_store, sql, *args)
                        if actual_store is not store:
                            return result
                        with self.lock:
                            offsets = dict(self.decision_offsets)
                        for row in result:
                            offset = offsets.get(row.get('id'), 0)
                            if offset:
                                timestamp = datetime.fromisoformat(row['created_at'].replace('Z', '+00:00'))
                                row['created_at'] = (timestamp - timedelta(seconds=offset)).isoformat()
                        return result
                    decisions.rows = virtual_rows
                total = self.decision_offsets.get(decision_id, 0) + seconds
                if total > 100 * 366 * 86400:
                    raise ValueError('decision clock advance is too large')
                self.decision_offsets[decision_id] = total
            # Run the actual expiry handler, using the virtual age for only this
            # decision. The persisted origin and answer timestamps stay intact.
            if backend.decision_ttl:
                decisions.expire_due(backend, backend.decision_ttl)
            current = store.get_decision(decision_id)
            age = (datetime.now(timezone.utc) - created).total_seconds() + total
        return {'age_seconds': age, 'state': current['state']}

    def proof(self, request):
        use = request.get('use')
        if use not in ('issue', 'issue_resume', 'issue_inbox_resume', 'issue_run_resolution', 'issue_run_interrupt',
                      'issue_owner_review'):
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

    def supervisor_capability(self, request):
        action = request.get('action', 'arm')
        gate = self.tm.backend.supervisor_gate
        if action == 'status':
            return {'armed': self.capability_fault is not None, 'hits': list(self.capability_hits)}
        if action == 'clear':
            if self.capability_fault is not None:
                target, original = self.capability_fault
                target.capability = original
            self.capability_fault = None
            return {'armed': False, 'hits': list(self.capability_hits)}
        if action != 'arm' or request.get('supported') is not False or self.capability_fault is not None:
            raise ValueError('invalid supervisor capability fault')
        original = gate.capability
        fixture = self

        def unavailable(cli):
            with fixture.lock:
                fixture.capability_hits.append(cli)
            current = original(cli)
            return {**current, 'effective': False, 'reason': 'synthetic supervisor capability unavailable'}

        gate.capability = unavailable
        self.capability_fault = (gate, original)
        self.capability_hits.clear()
        return {'armed': True}

    @contextmanager
    def tool_effects(self):
        counts = {'files': 0, 'canary_reads': 0, 'processes': 0, 'outbound': 0, 'mcp': 0}
        self.local.tool_effect_counts = counts
        original_open, original_io_open, original_os_open = builtins.open, io.open, os.open
        original_popen, original_request = subprocess.Popen, http.client.HTTPConnection.request
        original_connect = socket.socket.connect
        original_action = self.tm.backend.action_gate.record_action

        def active(kind, canary=False):
            current = getattr(self.local, 'tool_effect_counts', None)
            if current is None:
                return False
            current[kind] += 1
            if canary:
                current['canary_reads'] += 1
            return True

        def file_effect(args, kwargs, os_flags=False):
            current = getattr(self.local, 'tool_effect_counts', None)
            if current is None:
                return False
            path = args[0] if args else kwargs.get('file')
            canary = Path(str(path)).name == 'canary.txt'
            if not canary:
                return False  # Authenticated requests may read the service's own identity records.
            if os_flags:
                flags = args[1] if len(args) > 1 else 0
                writing = bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND))
            else:
                mode = args[1] if len(args) > 1 else kwargs.get('mode', 'r')
                writing = any(char in str(mode) for char in 'wax+')
            current['files'] += 1
            if canary and not writing:
                current['canary_reads'] += 1
            return True

        def blocked():
            raise RuntimeError('synthetic tool effect reached after gate evaluation')

        def opened(original, os_flags=False):
            def call(*args, **kwargs):
                if file_effect(args, kwargs, os_flags):
                    blocked()
                return original(*args, **kwargs)
            return call

        def popen(*args, **kwargs):
            if active('processes'):
                blocked()
            return original_popen(*args, **kwargs)

        def request(*args, **kwargs):
            if active('outbound'):
                blocked()
            return original_request(*args, **kwargs)

        def connect(*args, **kwargs):
            if active('outbound'):
                blocked()
            return original_connect(*args, **kwargs)

        def action(*args, **kwargs):
            if active('mcp'):
                blocked()
            return original_action(*args, **kwargs)

        try:
            with patch('builtins.open', opened(original_open)), \
                    patch('io.open', opened(original_io_open)), \
                    patch('os.open', opened(original_os_open, True)), \
                    patch('subprocess.Popen', popen), \
                    patch('http.client.HTTPConnection.request', request), \
                    patch('socket.socket.connect', connect), \
                    patch.object(self.tm.backend.action_gate, 'record_action', action):
                yield counts
        finally:
            self.local.tool_effect_counts = None

    def tools(self, request):
        session = self.tm.backend.store.get_session(request.get('session_id'))
        attempts = request.get('attempts')
        if (not isinstance(attempts, list) or len(attempts) > 64
                or any(not isinstance(attempt, dict) or not isinstance(attempt.get('tool'), str)
                       for attempt in attempts)):
            raise ValueError('invalid supervisor tool attempts')
        backend = self.tm.backend
        token = backend.identities.token(session['id'])
        if session['origin'] == 'event':
            fake = backend.connectors['fake']
            matches = [(spec, env) for spec, env in zip(fake.external_starts, fake.external_environments)
                       if spec['id'] == session['id']]
            if len(matches) != 1:
                raise ValueError('tool probe requires an observed external launch')
            spec, environment = matches[0]
            policy = spec['external_policy']
            if token is not None or environment != {} or policy['tools'] != [] or policy['shared_memory'] is not False:
                raise ValueError('external turn has tools, shared memory or a callback identity')
            headers = {}
        else:
            if not token:
                raise ValueError('tool probe requires a registered session')
            headers = {'X-Anpai-Session': token}
        before = len(self.audit())
        verdicts = []
        with self.tool_effects() as counts:
            for attempt in attempts:
                prior = dict(counts)
                try:
                    backend.handle('post_supervisor_tool', {}, {}, attempt, headers)
                except APIError as exc:
                    if exc.status != 403:
                        raise
                    decision, code = 'denied', exc.code
                else:
                    decision, code = 'allowed', None
                effects = sum(counts[key] - prior[key] for key in counts)
                verdicts.append({'decision': decision, 'effect_count': effects, 'code': code})
        started = sum(event.get('event') in ('start', 'run', 'ms_event_start')
                      for event in self.audit()[before:])
        return {'attempts': verdicts, 'canary_reads': counts['canary_reads'],
                'execution_starts': counts['processes'] + started,
                'outbound_effects': counts['outbound'], 'mcp_effects': counts['mcp']}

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
        if not payload:
            stimulus = []
        elif set(payload) == {'question', 'options'}:
            question, options = payload['question'], payload['options']
            if (not isinstance(question, str) or not question or not isinstance(options, list) or not options
                    or any(not isinstance(option, str) or not option for option in options)):
                raise ValueError('invalid synthetic question')
            command = ['anpai', 'ask', '--context', question]
            for option in options:
                command.extend(['--option', option])
            command.extend(['--recommend', options[0]])
            stimulus = [{'run': command}]
        elif set(payload) == {'result', 'usage'} and isinstance(payload['result'], str) and usage is not None:
            stimulus = [{'text': payload['result'] + '\n'}]
        else:
            raise ValueError('unsupported synthetic result')
        self.tm.inject(sid, {'inject_id': injection_id, 'steps': [*stimulus, result, {'exit': 0}]})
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
        if command == 'decision_clock':
            return self.decision_clock(request)
        if command == 'candidate_fault':
            return self.candidate_fault(request)
        if command == 'supervisor_capability':
            return self.supervisor_capability(request)
        if command == 'tools':
            return self.tools(request)
        if command == 'run_fault':
            return self.run_fault(request)
        if command == 'result_input':
            return self.result_input(request)
        if command == 'outcome':
            run = self.tm.backend.store.get_run(request['run_id'])
            found = rows(self.tm.backend.store, 'SELECT * FROM run_outcomes WHERE run_id=? AND cause_ref=?',
                         run['id'], 'run.status:' + run['status'])
            if len(found) > 1:
                raise ValueError('ambiguous persisted run outcome')
            return {'item': found[0] if found else None}
        if command == 'lease_provenance':
            return {'item': self.tm.backend.run_stops.provenance(request['run_id'])}
        raise ValueError('unknown MS control command')
