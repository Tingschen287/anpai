import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

from core.gate.supervisor import SupervisorGate
from core.store import Store, StoreError


class SupervisorGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / 'db')
        self.store = Store(self.path)
        self.addCleanup(self.store.close)
        self.store.create_bot('lead', 'Lead', {'type': 'supervisor'})
        self.store.create_bot('worker', 'Worker', {'type': 'worker'})
        self.store.create_session('s1', 'lead', 'fake', 'human', '/work')
        self.store.create_session('w1', 'worker', 'fake', 'human', '/work')
        self.driver = SimpleNamespace(supervisor_capabilities=frozenset({'ledger_read_once', 'task'}))
        self.gate = SupervisorGate(self.store, {
            'fake': self.driver, 'grok': SimpleNamespace(), 'opencode': SimpleNamespace(),
        })
        self.store.register_input_resource('r1', 'fake', None)
        self.store.link_session_resource('s1', 'r1')
        self.store.create_turn('t1', 's1')

    def authorize(self, operation, headers=None):
        self.gate.authorize_request(self.store.get_session('s1'), operation, headers or {})

    def test_supervisor_http_access_is_default_deny_and_profile_can_narrow(self):
        for operation in ('get_bots', 'post_v1_content', 'post_decisions', 'post_reviews'):
            with self.subTest(operation=operation), self.assertRaises(StoreError) as caught:
                self.authorize(operation)
            self.assertEqual(caught.exception.code, 'FORBIDDEN')
        self.authorize('post_tasks')
        self.gate.authorize_request(self.store.get_session('w1'), 'post_v1_content', {})

    def test_read_receipt_survives_another_store_connection(self):
        self.authorize('get_decisions')
        second = Store(self.path)
        self.addCleanup(second.close)
        receipt = second._conn.execute("SELECT response FROM idempotency WHERE key='t1'").fetchone()
        self.assertEqual(json.loads(receipt[0]), {
            'session_id': 's1', 'turn_id': 't1', 'operation': 'get_decisions',
        })
        recreated = SupervisorGate(second, {'fake': self.driver})
        with self.assertRaises(StoreError):
            recreated.authorize_request(second.get_session('s1'), 'get_status', {})
        self.store.transition_turn('t1', 'succeeded')
        with self.assertRaises(StoreError):
            self.authorize('get_status')
        self.store.create_turn('t2', 's1')
        with self.assertRaises(StoreError):
            self.authorize('get_decisions', {'x-anpai-wait': 'decision-id'})
        self.authorize('get_status')

    def test_concurrent_reads_admit_exactly_one(self):
        def attempt(operation):
            try:
                self.authorize(operation)
            except StoreError as exc:
                return exc.code
            return 'allowed'

        with ThreadPoolExecutor(max_workers=8) as pool:
            outcomes = list(pool.map(attempt, ['get_decisions', 'get_status'] * 4))
        self.assertEqual(outcomes.count('allowed'), 1)
        self.assertEqual(outcomes.count('FORBIDDEN'), 7)

    def test_session_creation_requires_an_executable_capability(self):
        lead = self.store.get_bot('lead')
        self.gate.require_session(lead, {'cli': 'fake'})
        for cli in ('claude-code', 'acp', 'codex', 'grok', 'opencode', 'unregistered'):
            with self.subTest(cli=cli), self.assertRaises(StoreError) as caught:
                self.gate.require_session(lead, {'cli': cli})
            self.assertEqual(caught.exception.code, 'FORBIDDEN')
        for cli in ('grok', 'opencode'):
            self.gate.require_session(self.store.get_bot('worker'), {'cli': cli})

    def test_role_change_keeps_old_supervisor_session_restricted(self):
        lead = self.store.get_bot('lead')
        self.store.update_bot('lead', {'type': 'worker'}, 1)
        self.assertTrue(self.gate.applies(self.store.get_session('s1')))
        with self.assertRaises(StoreError):
            self.gate.require_session(self.store.get_bot('lead'), {'cli': 'fake'},
                                      locked_definition=lead['definition'])

    def test_public_capability_does_not_expose_native_mappings(self):
        self.assertEqual(self.gate.capability('fake'), {
            'effective': True, 'capabilities': ['ledger_read_once', 'task'],
        })
        self.assertEqual(set(self.gate.capability('grok')), {'effective', 'capabilities', 'reason'})

    def test_tool_lookup_is_closed_to_native_execution(self):
        self.assertEqual(self.gate.tool_operation('status'), 'get_status')
        for name in ('Read', 'Bash', 'Python', 'HTTP', 'MCP', 'anpai status'):
            with self.subTest(name=name), self.assertRaises(StoreError) as caught:
                self.gate.tool_operation(name)
            self.assertEqual(caught.exception.code, 'FORBIDDEN')


if __name__ == '__main__':
    unittest.main()
