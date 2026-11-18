"""Availability, configuration and external-event isolation of the production registry."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

from core.api import APIError
from core.backend import Backend, ledger, seed
from core.backend.events import rows
from core.connectors.wiring import production_connectors


class ConnectorWiringTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.bin = root / 'bin'
        self.bin.mkdir()
        self.enterContext(patch.dict(os.environ, {'PATH': str(self.bin)}))
        self.enterContext(patch('core.connectors.wiring.account_home', return_value=root))
        self.install('grok')
        self.install('claude')
        self.store = self.enterContext(ledger(root / 'data'))
        self.store.register_principal('local', 'human', 'mac_signed')
        self.backend = Backend(self.store, root / 'data',
                               production_connectors(self.store, root, [str(self.bin / 'claude')]))
        self.addCleanup(self.backend.close)

    def install(self, name):
        path = self.bin / name
        path.write_text('#!/bin/sh\nexit 99\n', encoding='utf-8')
        path.chmod(0o700)

    def call(self, op, body=None, headers=None, **params):
        return self.backend.handle(op, params, {}, body,
                                   {'Idempotency-Key': uuid.uuid4().hex, **(headers or {})})[1]

    def assert_conflict(self, op, body, reason, **kwargs):
        with self.assertRaises(APIError) as caught:
            self.call(op, body, **kwargs)
        self.assertEqual((caught.exception.status, caught.exception.code, caught.exception.message),
                         (409, 'CONFLICT', reason))

    def test_normal_registry_and_external_event_boundary(self):
        items = {item['id']: item for item in self.call('get_connectors')['items']}
        self.assertEqual(set(items), {'acp', 'claude-code', 'codex', 'grok'})
        work = self.backend.m3.work
        for cli, name in [('acp', 'kimi'), ('codex', 'codex'), ('grok', 'grok')]:
            with self.subTest(cli=cli):
                self.install(name)
                bot = {'definition': {'executors': [{'cli': cli}]}}
                self.assertEqual(work.isolation(bot), 'none')
                self.assertEqual(work.restriction(bot), '外部会话隔离未就绪，已放入列表')
        self.assertEqual(work.isolation({'definition': seed.DEFAULT}), 'tool_policy')
        self.assertTrue(items['grok']['capabilities']['stream_json'])
        self.assertNotIn('unavailable_reason', items['grok'])

    def test_missing_executable_rejects_create_replace_and_dispatch(self):
        worker_def = {**seed.DEFAULT, 'name': 'worker',
                      'executors': [{'cli': 'grok', 'model': 'fixture', 'effort': 'default'}]}
        owner = self.call('post_bots', seed.DEFAULT)
        worker = self.call('post_bots', worker_def)
        sid = self.call('post_sessions', {'bot_id': worker['id'], 'workdir': '.'})['id']
        (self.bin / 'grok').unlink()
        reason = 'grok CLI executable not found or not executable'
        item = next(c for c in self.call('get_connectors')['items'] if c['id'] == 'grok')
        self.assertEqual(item['unavailable_reason'], reason)
        self.assertIsNone(item['capabilities']['stream_json'])
        self.assert_conflict('post_bots', worker_def, reason)
        self.assert_conflict('put_bots_id', worker_def, reason, id=worker['id'],
                             headers={'If-Match': '"1"'})
        self.assertEqual(self.call('get_bots_id', id=worker['id'])['version'], 1)
        self.assert_conflict('post_sessions', {'bot_id': worker['id'], 'workdir': '.'}, reason)
        task = self.call('post_tasks', {'title': 'fixture', 'owner_bot': owner['id'],
                                       'change': False, 'graph_ref': None, 'line_id': None})
        self.assert_conflict('post_runs', {'task_id': task['id'], 'executor': worker['id'],
                                         'model': 'fixture', 'effort': 'default', 'session_id': sid,
                                         'bot_version': worker['version'], 'task_revision': task['revision']}, reason)
        self.assertEqual(rows(self.store, 'SELECT id FROM runs'), [])
        self.assertEqual(rows(self.store, 'SELECT id FROM session_turns'), [])

    def test_grok_effort_cannot_supply_cli_flags(self):
        definition = {**seed.DEFAULT,
                      'executors': [{'cli': 'grok', 'model': 'fixture', 'effort': '--always-approve'}]}
        self.assert_conflict('post_bots', definition, 'grok requires a reasoning effort value')
