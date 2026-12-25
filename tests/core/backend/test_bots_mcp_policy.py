"""Bot MCP policy guardrails and GET /v1/mcps endpoint tests."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

from core.api import APIError
from core.backend import Backend, Connector, ledger


BOT = {
    'name': 'lead',
    'avatar': 'L',
    'type': 'lead',
    'mode': 'resident',
    'executors': [{'cli': 'script', 'model': 'fixture', 'effort': 'low'}],
    'studio': 'm1',
    'brief': 'm1/brief.md',
    'listen': {'version': 1, 'rules': []},
    'trust': 'owner',
}


class _ScriptConnector(Connector):
    version, capabilities = 'test', {'interrupt': True}
    supervisor_capabilities = frozenset({'conversation', 'decision', 'task', 'dispatch', 'ledger_read_once'})

    def start(self, session, executor):
        return 'native-' + session['id']

    def send(self, turn, text):
        pass

    def interrupt(self, turn):
        pass


class BotsMcpPolicyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.dir = self.root / 'data'
        brief = self.root / 'workspace' / BOT['brief']
        brief.parent.mkdir(parents=True)
        brief.write_text('Synthetic brief', encoding='utf-8')
        self.store = ledger(self.dir)
        self.addCleanup(self.store.close)
        self.backend = Backend(self.store, self.dir, {'script': _ScriptConnector()}).start()
        self.addCleanup(self.backend.close)

    def call(self, op, body=None, headers=None, query=None, **params):
        merged_headers = {'Idempotency-Key': uuid.uuid4().hex, **(headers or {})}
        return self.backend.handle(op, params, query or {}, body, merged_headers)

    def assert_fails(self, status, code, message_part, *args, **kwargs):
        with self.assertRaises(APIError) as caught:
            self.call(*args, **kwargs)
        self.assertEqual((caught.exception.status, caught.exception.code), (status, code))
        if message_part is not None:
            self.assertIn(message_part, caught.exception.message)

    def test_owner_bot_accepts_allowed_mcps_and_allow_slash_commands(self):
        legacy_status, legacy = self.call('post_bots', BOT)
        self.assertEqual(legacy_status, 201)
        self.assertNotIn('allowed_mcps', legacy)
        self.assertNotIn('allow_slash_commands', legacy)

        configured = {**BOT, 'name': 'lead-mcp', 'allowed_mcps': ['mail', 'onepage'], 'allow_slash_commands': True}
        status, created = self.call('post_bots', configured)
        self.assertEqual(status, 201)
        self.assertEqual(created['allowed_mcps'], ['mail', 'onepage'])
        self.assertIs(created['allow_slash_commands'], True)
        self.assertEqual(self.call('get_bots_id', id=created['id'])[1], created)

        updated_body = {**configured, 'allowed_mcps': ['playwright'], 'allow_slash_commands': False}
        status, updated = self.call('put_bots_id', updated_body, {'If-Match': '"1"'}, id=created['id'])
        self.assertEqual(status, 200)
        self.assertEqual(updated['allowed_mcps'], ['playwright'])
        self.assertIs(updated['allow_slash_commands'], False)

    def test_reserved_anpai_mcp_rejected_on_create_and_replace(self):
        self.assert_fails(400, 'INVALID_REQUEST', 'anpai 为系统保留 MCP 名称',
                          'post_bots', {**BOT, 'allowed_mcps': ['mail', 'anpai']})
        _, bot = self.call('post_bots', BOT)
        self.assert_fails(400, 'INVALID_REQUEST', 'anpai 为系统保留 MCP 名称',
                          'put_bots_id', {**BOT, 'allowed_mcps': ['anpai']}, {'If-Match': '"1"'}, id=bot['id'])

    def test_external_trust_refuses_allowed_mcps_and_slash_commands(self):
        external = {**BOT, 'trust': 'external'}
        for patch_fields in (
            {'allowed_mcps': ['mail']},
            {'allow_slash_commands': True},
            {'allowed_mcps': ['mail'], 'allow_slash_commands': True},
        ):
            with self.subTest(create=patch_fields):
                self.assert_fails(400, 'INVALID_REQUEST', '仅本机 owner 角色可开启本机 MCP 白名单或斜杠指令',
                                  'post_bots', {**external, **patch_fields})

        # Empty allowed_mcps and False allow_slash_commands are harmless on external bots.
        status, ext_bot = self.call('post_bots', {**external, 'allowed_mcps': [], 'allow_slash_commands': False})
        self.assertEqual(status, 201)

        # Updating an existing bot to external with allowed_mcps or allow_slash_commands is also refused.
        _, owner_bot = self.call('post_bots', {**BOT, 'allowed_mcps': ['mail'], 'allow_slash_commands': True})
        for patch_fields in (
            {'trust': 'external', 'allowed_mcps': ['mail']},
            {'trust': 'external', 'allow_slash_commands': True},
        ):
            with self.subTest(replace=patch_fields):
                self.assert_fails(400, 'INVALID_REQUEST', '仅本机 owner 角色可开启本机 MCP 白名单或斜杠指令',
                                  'put_bots_id', {**BOT, **patch_fields}, {'If-Match': '"1"'}, id=owner_bot['id'])

    def test_schema_rejects_duplicate_invalid_or_excessive_allowed_mcps(self):
        for bad in (
            {'allowed_mcps': ['mail', 'mail']},
            {'allowed_mcps': ['bad name']},
            {'allowed_mcps': ['']},
            {'allowed_mcps': [f'm{i}' for i in range(33)]},
            {'allow_slash_commands': 'true'},
        ):
            with self.subTest(bad=bad):
                self.assert_fails(400, 'INVALID_REQUEST', None, 'post_bots', {**BOT, **bad})

    def test_get_mcps_returns_local_catalog_and_requires_window_caller(self):
        fake_home = self.root / 'fake-home'
        fake_home.mkdir()
        (fake_home / '.claude.json').write_text(json.dumps({
            'mcpServers': {'mail': {'command': 'mail-mcp', 'env': {'KEY': 'SYNTHETIC_SECRET'}}},
        }), encoding='utf-8')
        with patch('core.connectors.mcp_catalog.Path.home', return_value=fake_home):
            status, body = self.call('get_mcps')
        self.assertEqual(status, 200)
        self.assertEqual(body, {'items': [{'name': 'mail', 'sources': ['claude'], 'transport': 'stdio'}]})
        self.assertNotIn('SYNTHETIC_SECRET', json.dumps(body))

        # Session callers are rejected with 403 FORBIDDEN.
        self.assert_fails(403, 'FORBIDDEN', None, 'get_mcps', headers={'X-Anpai-Session': 'bot-session'})


if __name__ == '__main__':
    unittest.main()
