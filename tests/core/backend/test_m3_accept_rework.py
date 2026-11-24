"""M3 acceptance regressions using an isolated ledger and synthetic callbacks."""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core.api import APIError
from core.api.service import LocalService
from core.backend import Backend, ledger, seed
from core.backend.events import rows
from core.store import StoreError

ROOT = Path(__file__).resolve().parents[3]
BASE = '53f47d36c0e63320c2fcad515a89756f3cf811b7'
LEGACY_WRITER = """
import json
import sys
from pathlib import Path
from unittest.mock import patch

from core.api.service import LocalService
from core.backend import Backend, ledger

root = Path(sys.argv[1])
window, session, action = json.load(sys.stdin)
with ledger(root) as store:
    store.register_principal('local', 'human', 'mac_signed')
    backend = Backend(store, root)
    notify = ('core', None, 'notify')
    backend.action_gate.catalog[notify]['parameters'] = {'type': 'object'}
    backend.action_gate.set_outcome(notify, 'decision')
    with patch('core.identity.sessions.secrets.token_urlsafe', return_value=session):
        backend.identities.issue('synthetic-session', 'synthetic-bot', 'owner')
    with patch('core.api.service.secrets.token_urlsafe', return_value=window):
        service = LocalService(root, backend, backend.events).start()
    try:
        status, saved = backend.handle('post_actions', {}, {}, action, {'Idempotency-Key': 'legacy'})
        assert status == 201 and saved['decision_id'] and saved['arguments'] == action['arguments']
        print(json.dumps({'id': saved['id'], 'decision_id': saved['decision_id']}))
    finally:
        service.close()
        backend.close()
"""


class M3AcceptReworkTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = ledger(self.root)
        self.addCleanup(self.store.close)
        self.store.register_principal('local', 'human', 'mac_signed')
        self.store.register_principal('plugin:fixture', 'plugin', 'stdio')
        self.configured = 'synthetic configured opaque marker'
        self.backend = Backend(self.store, self.root, m3_config={
            'plugin_sources': {'fixture': ['synthetic']}, 'secrets': [self.configured]})
        self.addCleanup(self.backend.close)
        self.runtime = self.backend.m3
        self.permissions = ['events.emit', 'panels.update']
        self.panel = {'id': 'list', 'title': 'Items', 'slot': 'right', 'kind': 'list'}
        self.runtime.host.connections['fixture'] = SimpleNamespace(process=None, manifest={
            'id': 'fixture', 'events': ['synthetic'], 'permissions': self.permissions, 'panels': [self.panel]})
        self.store.register_plugin('fixture', 'a' * 64, enabled=True,
                                   declared_permissions=self.permissions)
        self.store.update_plugin_access('fixture', expected_revision=1, grants=self.permissions)
        self.params = dict(source='synthetic', sender_id='sender', dedupe_key='one', raw_text='合成事件')

    def call(self, operation, body, key, *, event_id=None, headers=None):
        return self.backend.handle(operation, {'id': event_id} if event_id else {}, {}, body,
                                   {'Idempotency-Key': key, **(headers or {})})

    def revoke(self, permission):
        revision = self.store.get_plugin_access('fixture')['revision']
        self.store.update_plugin_access('fixture', expected_revision=revision,
                                        grants=[item for item in self.permissions if item != permission])

    async def test_retry_failed_triage_is_window_only_and_idempotent(self):
        calls = []

        async def triage(data):
            calls.append(data['text'])
            if len(calls) == 1:
                raise TimeoutError
            return {'category': 'message', 'urgency': 'normal', 'summary': '合成摘要'}

        self.backend.intake.triage = triage
        bot = {**seed.DEFAULT, 'listen': {'version': 1, 'rules': [
            {'match': {'source': 'synthetic'}, 'route': 'list'}]}}
        self.store.create_bot('listener', 'Listener', bot)
        event = self.backend.intake.receive(**self.params, principal='local')
        eid = event['id']
        await self.runtime.process(eid)
        self.assertEqual(self.store.get_event(eid)['processing']['status'], 'failed')
        await self.runtime.process(eid)
        self.assertEqual(calls, [self.params['raw_text']])

        op = 'post_events_id_retry'
        with patch.object(self.runtime, 'schedule') as schedule:
            status, claimed = self.call(op, {}, 'retry', event_id=eid)
            self.assertEqual(status, 200)
            self.assertEqual(claimed['processing']['status'], 'pending')
            self.assertEqual(self.call(op, {}, 'retry', event_id=eid), (200, claimed))
            with self.assertRaises(APIError) as busy:
                self.call(op, {}, 'retry-again', event_id=eid)
            self.assertEqual((busy.exception.status, busy.exception.code), (409, 'CONFLICT'))
            schedule.assert_called_once_with(eid)

        await self.runtime.process(eid)
        await self.runtime.process(eid)
        self.assertEqual(calls, [self.params['raw_text']] * 2)
        recovered = self.store.get_event(eid)
        self.assertEqual((recovered['route'], recovered['triage']['summary']), ('list', '合成摘要'))
        self.assertEqual(recovered['raw_ref'], event['raw_ref'])
        self.assertEqual(self.store.list_events()['items'], [recovered])
        with self.assertRaises(APIError) as routed:
            self.call(op, {}, 'now-routed', event_id=eid)
        self.assertEqual((routed.exception.status, routed.exception.code), (409, 'CONFLICT'))
        with self.assertRaises(APIError) as session:
            self.call(op, {}, 'as-session', event_id=eid, headers={'X-Anpai-Session': 'synthetic'})
        self.assertEqual((session.exception.status, session.exception.code), (403, 'FORBIDDEN'))

    async def test_shared_redaction_covers_event_action_panel_decision_and_receipts(self):
        issued = 'synthetic issued opaque marker'
        window = 'synthetic-window-opaque-marker'
        label = 'synthetic-labeled-value'
        service = LocalService(self.root, self.backend, self.backend.events)
        with patch('core.api.service.secrets.token_urlsafe', return_value=window):
            service.start()
        self.addCleanup(service.close)
        with patch.object(self.backend.identities, 'redaction_values', return_value=(issued,)):
            message = f'{self.configured}, {issued}, {window}, password={label}'
            await self.runtime.emit('fixture', {**self.params, 'raw_text': message},
                                    self.runtime.authorize('fixture'))
            await self.runtime.panel('fixture', {**self.panel, 'data': {'items': [
                {'id': '1', 'label': message}]}}, self.runtime.authorize('fixture'))
            action = {'target': {'kind': 'core'}, 'action': 'notify', 'arguments': {'text': message}}
            action_result = self.call('post_actions', action, 'action')[1]
            self.assertEqual(self.call('post_actions', action, 'action')[1], action_result)
            decision = {'context': message, 'options': ['继续', '停止'], 'recommend': '停止', 'action': action,
                        'action_approve_option': '继续'}
            decision_result = self.call('post_decisions', decision, 'decision')[1]
            self.assertEqual(self.call('post_decisions', decision, 'decision')[1], decision_result)

        event, = self.store.list_events()['items']
        stored = [self.backend.intake.files.read(event['raw_ref']), action_result, decision_result,
                  self.store.get_action_invocation(action_result['id']),
                  self.store.get_decision(decision_result['id']),
                  self.store.stream_panel('fixture', 'list'), self.store.stream_events(),
                  rows(self.store, 'SELECT key,response FROM idempotency')]
        for index, value in enumerate(stored):
            with self.subTest(surface=index):
                serialized = json.dumps(value)
                self.assertTrue(all(marker not in serialized for marker in (
                    self.configured, issued, window, label)), 'synthetic marker was persisted or returned')
                self.assertIn('[REDACTED]', serialized)

    async def test_legacy_action_receipt_and_history_are_filtered_on_reopen(self):
        issued = 'synthetic issued opaque marker'
        request = {'target': {'kind': 'core'}, 'action': 'notify', 'arguments': {'text': f'prefix {issued}'}}
        root = self.root / 'legacy'
        with ledger(root) as store:
            store.register_principal('local', 'human', 'mac_signed')
            writer = Backend(store, root)
            try:
                # The base writer did not supply issued values to the action gate.
                with patch.object(writer.action_gate, '_issued_secrets', tuple):
                    status, saved = writer.handle('post_actions', {}, {}, request, {'Idempotency-Key': 'legacy'})
                self.assertEqual(status, 201)
                self.assertEqual(saved['arguments'], request['arguments'])
            finally:
                writer.close()

        with ledger(root) as store:
            reader = Backend(store, root)
            try:
                reader.set_window_redaction_value(issued)
                for op, params, body, headers, status in (
                    ('post_actions', {}, request, {'Idempotency-Key': 'legacy'}, 201),
                    ('get_action_invocation', {'id': saved['id']}, None, {}, 200),
                    ('get_action_invocations', {}, None, {}, 200),
                ):
                    with self.subTest(operation=op):
                        code, result = reader.handle(op, params, {}, body, headers)
                        self.assertEqual(code, status)
                        if op == 'get_action_invocations':
                            result, = result['items']
                        self.assertEqual(result, {**saved, 'arguments': {'text': 'prefix [REDACTED]'}})
            finally:
                reader.close()

    async def test_base_approval_ledger_reopens_without_issued_values(self):
        window = 'fixture-window-' + 'W' * 27 + 'A'
        session = 'fixture-session-' + 'S' * 26 + 'A'
        action = {'target': {'kind': 'core'}, 'action': 'notify', 'arguments': {
            window: 'window argument',
            session: 'session argument',
            '[REDACTED]': {'text': f'prefix\n{window} and\t{session} suffix'},
        }}
        expected = {
            '[REDACTED]': {'text': 'prefix\n[REDACTED] and\t[REDACTED] suffix'},
            '[REDACTED]#2': 'session argument',
            '[REDACTED]#3': 'window argument',
        }
        root = self.root / 'legacy'
        base_tree = self.root / 'base'
        base_tree.mkdir()
        archive = subprocess.check_output(['git', 'archive', BASE, 'contracts', 'core'], cwd=ROOT)
        subprocess.run(['tar', '-xf', '-', '-C', str(base_tree)], input=archive, check=True)
        recorded = subprocess.check_output(
            [sys.executable, '-B', '-c', LEGACY_WRITER, str(root)], cwd=base_tree,
            env={'PATH': os.defpath, 'LC_ALL': 'C'}, text=True,
            input=json.dumps([window, session, action]))
        saved = json.loads(recorded)

        fields = (('action_invocations', 'arguments', ()),
                  ('idempotency', 'response', ('arguments',)),
                  ('decisions', 'action', ('arguments',)),
                  ('stream_events', 'data', ('action', 'arguments')))

        def hits(db, table, field):
            return db.execute(f'SELECT count(*) FROM {table} WHERE instr({field}, ?) OR instr({field}, ?)',
                              (window, session)).fetchone()[0]

        def increment_ids(db):
            return db.execute('SELECT seq, epoch, type FROM stream_events ORDER BY seq').fetchall()

        def stored_columns(db):
            return [db.execute(f'SELECT {field} FROM {table}').fetchall() for table, field, _ in fields]

        db_uri = (root / 'ledger.sqlite3').as_uri() + '?mode=ro'
        with closing(sqlite3.connect(db_uri, uri=True)) as db:
            self.assertEqual([hits(db, table, field) for table, field, _ in fields], [1, 1, 1, 1])
            legacy_increments = increment_ids(db)
            legacy_columns = stored_columns(db)
        (root / 'backups').rename(self.root / 'base-backups')

        connect = sqlite3.connect

        def connect_with_failed_stream_update(*args, **kwargs):
            def authorizer(operation, table, column, *_):
                if (operation, table, column) == (sqlite3.SQLITE_UPDATE, 'stream_events', 'data'):
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            db = connect(*args, **kwargs)
            db.set_authorizer(authorizer)
            return db

        with patch('core.store.sqlite.sqlite3.connect', side_effect=connect_with_failed_stream_update):
            with self.assertRaisesRegex(StoreError, 'not authorized'):
                ledger(root)
        with closing(sqlite3.connect(db_uri, uri=True)) as db:
            self.assertTrue(stored_columns(db) == legacy_columns, 'failed scrub changed legacy rows')
        self.assertFalse((root / 'backups').exists())

        with ledger(root) as store:
            reader = Backend(store, root)
            with patch('core.api.service.secrets.token_urlsafe', return_value='fixture-new-window'):
                service = LocalService(root, reader, reader.events).start()
            try:
                def request(op, *, params=None, body=None, headers=None):
                    return reader.handle(op, params or {}, {}, body, headers or {})[1]

                snapshot = reader.events.snapshot()
                increment, = reader.events.page(0, 50, snapshot['epoch'])['items']
                self.assertEqual(increment['type'], 'decision.created')
                receipts = {
                    'receipt': request('post_actions', body=action, headers={'Idempotency-Key': 'legacy'}),
                    'detail': request('get_action_invocation', params={'id': saved['id']}),
                    'history': request('get_action_invocations')['items'][0],
                }
                decisions = {
                    'decision list': request('get_decisions')['items'][0],
                    'snapshot': snapshot['objects']['decisions'][0],
                    'increment': increment['data'],
                }
                for surface, value in receipts.items():
                    with self.subTest(surface=surface):
                        self.assertEqual(value['id'], saved['id'])
                        self.assertEqual(value['decision_id'], saved['decision_id'])
                        self.assertTrue(value['arguments'] == expected, 'legacy action arguments changed')
                for surface, value in decisions.items():
                    with self.subTest(surface=surface):
                        self.assertEqual(value['id'], saved['decision_id'])
                        self.assertTrue(value['action']['arguments'] == expected, 'legacy decision arguments changed')
            finally:
                service.close()
                reader.close()

        backup, = (root / 'backups').glob('ledger-*.sqlite')
        with closing(sqlite3.connect(db_uri, uri=True)) as db:
            upgraded_columns = stored_columns(db)
        for location, uri in (('ledger', db_uri), ('daily backup', backup.as_uri() + '?mode=ro')):
            with closing(sqlite3.connect(uri, uri=True)) as db:
                self.assertEqual(increment_ids(db), legacy_increments)
                for (table, field, path), entries in zip(fields, stored_columns(db)):
                    with self.subTest(location=location, column=f'{table}.{field}'):
                        self.assertEqual(hits(db, table, field), 0)
                        (payload,), = entries
                        arguments = json.loads(payload)
                        for part in path:
                            arguments = arguments[part]
                        self.assertEqual(len(arguments), len(expected))
                        self.assertTrue(arguments == expected, 'stored legacy arguments changed')
        backup_bytes = backup.read_bytes()
        self.assertTrue(all(value.encode() not in backup_bytes for value in (window, session)),
                        'daily backup retained an issued value outside the active rows')

        with ledger(root) as store:
            invocation = store.get_action_invocation(saved['id'])
            decision = store.get_decision(saved['decision_id'])
            self.assertEqual(invocation['decision_id'], decision['id'])
            self.assertTrue(invocation['arguments'] == expected, 'action arguments changed on a second open')
            self.assertTrue(decision['action']['arguments'] == expected, 'decision arguments changed on a second open')
        with closing(sqlite3.connect(db_uri, uri=True)) as db:
            self.assertTrue(stored_columns(db) == upgraded_columns, 'ledger rows changed on a second open')

    async def test_revoke_after_event_precheck_rejects_uncommitted_legacy_event(self):
        save = self.backend.intake.files.save

        def save_then_revoke(text):
            result = save(text)
            self.revoke('events.emit')
            return result

        with patch.object(self.backend.intake.files, 'save', side_effect=save_then_revoke):
            with self.assertRaises(StoreError) as denied:
                await self.runtime.emit('fixture', self.params, self.runtime.authorize('fixture'))
        self.assertEqual(denied.exception.code, 'FORBIDDEN')
        self.assertEqual(self.store.list_events()['items'], [])
        self.assertEqual(self.store.stream_events()['items'], [])
        self.assertEqual(rows(self.store, 'SELECT key FROM idempotency'), [])

    async def test_revoke_after_panel_precheck_rejects_uncommitted_update(self):
        original = self.runtime.action_gate._filter

        def filter_then_revoke(value):
            result = original(value)
            self.revoke('panels.update')
            return result

        panel = {**self.panel, 'data': {'items': []}}
        with patch.object(self.runtime.action_gate, '_filter', side_effect=filter_then_revoke):
            with self.assertRaises(StoreError) as denied:
                await self.runtime.panel('fixture', panel, self.runtime.authorize('fixture'))
        self.assertEqual(denied.exception.code, 'FORBIDDEN')
        self.assertIsNone(self.store.stream_panel('fixture', 'list'))
        self.assertEqual(self.store.stream_events()['items'], [])
