"""Workspace action receipts reach the Action through Store.finish_local_action only."""
import http.client
import json
import shutil
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from core.api import LocalService
from core.backend import Backend, ledger
from core.memory.workspace import root as memory_workspace
from core.store import Store


class WorkspaceReceiptTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.data = self.root / 'data'
        self.data.mkdir()
        self.store = ledger(self.data)
        self.addCleanup(self.store.close)
        self.store.register_principal('local', 'human', 'mac_signed')
        self.backend = Backend(self.store, self.data)
        self.addCleanup(self.backend.close)
        self.backend.start()
        self.service = LocalService(self.data, backend=self.backend, events=self.backend.events).start()
        self.addCleanup(self.service.close)
        # The shipped entry loads an action's domain module from its own directory,
        # so a synthetic release beside a copy of the entry supplies the two actions.
        connection = self.backend.m3.workspace_builtin
        release = self.root / 'release'
        release.mkdir()
        entry = release / 'plugin.py'
        shutil.copyfile(connection.manifest['run'][-1], entry)
        connection.manifest['run'][-1] = str(entry)
        (release / 'initialize.py').write_text(
            "def initialize(path, studio, brief, enabled):\n"
            "    if studio == 'slow-fixture':\n"
            "        import time\n"
            "        time.sleep(0.2)\n"
            "    if not enabled:\n"
            "        return {'error': {'code': 'not_implemented'}}\n"
            "    return {'id': 'workspace-fixture', 'studio': studio, 'brief': brief}\n",
            encoding='utf-8')
        (release / 'health.py').write_text(
            "def check(path):\n"
            "    return {'id': 'check-fixture', 'passed': True, 'issues': []}\n",
            encoding='utf-8')

    def call(self, method, path, body=None, key=None):
        headers = {'Authorization': 'Bearer ' + self.service.token}
        if key is not None:
            headers['Idempotency-Key'] = key
        data = None if body is None else json.dumps(body).encode()
        if data is not None:
            headers['Content-Type'] = 'application/json'
        connection = http.client.HTTPConnection(*self.service.address, timeout=10)
        try:
            connection.request(method, path, data, headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def workspace(self, action, key, **arguments):
        body = {'target': {'kind': 'plugin', 'plugin_id': 'workspace'},
                'action': action, 'arguments': arguments}
        return self.call('POST', '/v1/plugins/workspace/actions/' + action, body, key)

    def arguments(self, studio='studio-fixture'):
        return dict(path=str(self.root / 'target'), studio=studio, brief='studio-fixture/brief.md', enabled=True)

    def output(self, action):
        status, body = self.call('GET', '/v1/content/' + action['output_ref']['sha256'])
        self.assertEqual(status, 200)
        return json.loads(body['text'])

    def test_mount_switches_default_memory_workspace(self):
        target = self.root / 'target'
        target.mkdir()
        self.assertNotEqual(memory_workspace(self.backend), target.resolve())
        status, action = self.workspace('mount', 'mount-memory-root', path=str(target))
        self.assertEqual((status, action['status']), (201, 'succeeded'))
        self.assertEqual(memory_workspace(self.backend), target.resolve())

    def test_success_and_failure_receipts_are_written_by_the_store_once(self):
        with patch.object(Store, 'finish_local_action', autospec=True, wraps=Store.finish_local_action) as finish:
            status, action = self.workspace('initialize', 'initialize-success', **self.arguments())
            self.assertEqual((status, action['status'], action['executed'], action['shadow']),
                             (201, 'succeeded', True, False))
            # The setup receipt names the project the workspace belongs to, here named after its directory.
            self.assertEqual(self.output(action), {'id': 'workspace-fixture', 'studio': 'studio-fixture',
                                                   'brief': 'studio-fixture/brief.md', 'default_project': 'target'})
            failed_arguments = dict(self.arguments(), enabled=False)
            status, failed = self.workspace('initialize', 'initialize-failed', **failed_arguments)
            self.assertEqual((status, failed['status'], failed['executed']), (201, 'failed', True))
            self.assertEqual(self.output(failed), {'error': {'code': 'not_implemented'}})
            status, checked = self.workspace('check', 'check-success', path=str(self.root))
            self.assertEqual((status, checked['status']), (201, 'succeeded'))
            self.assertEqual(self.output(checked)['passed'], True)
            replay = self.workspace('initialize', 'initialize-success', **self.arguments())
            self.assertEqual(replay, (201, action))
        self.assertEqual([(call.args[1:], call.kwargs) for call in finish.call_args_list], [
            ((action['id'], 'succeeded'), {'output_ref': action['output_ref']}),
            ((failed['id'], 'failed'), {'output_ref': failed['output_ref']}),
            ((checked['id'], 'succeeded'), {'output_ref': checked['output_ref']}),
        ])
        saved = {item['id']: item for item in self.store.list_action_invocations()['items']}
        self.assertEqual({name: (item['status'], item['output_ref']) for name, item in saved.items()},
                         {action['id']: ('succeeded', action['output_ref']),
                          failed['id']: ('failed', failed['output_ref']),
                          checked['id']: ('succeeded', checked['output_ref'])})
        with Store(self.data / 'ledger.sqlite3') as reopened:
            for name, item in saved.items():
                self.assertEqual(reopened.get_action_invocation(name)['output_ref'], item['output_ref'])
                self.assertEqual(len(reopened.get_action_invocation(name)['checks']), 3)

    def assert_fenced(self, start_first):
        calls = []

        def fail(invocation_id):
            calls.append(invocation_id)
            if start_first:
                self.store.start_local_action(invocation_id)
            raise RuntimeError('synthetic delivery failure')

        with patch.object(self.backend.m3, 'deliver_workspace_action', side_effect=fail):
            status, _ = self.workspace('initialize', 'delivery-failure', **self.arguments())
            self.assertEqual(status, 409)
            item = self.store.get_action_invocation(calls[0])
            self.assertEqual((item['status'], item['executed'], item['output_ref']), ('unknown', start_first, None))
            self.assertEqual(self.workspace('initialize', 'delivery-failure', **self.arguments())[0], 409)
            self.assertEqual(len(calls), 1)
            if not start_first:
                with self.assertRaises(Exception):
                    self.store.start_local_action(calls[0])

    def test_failure_before_claim_is_fenced_and_cannot_start_later(self):
        self.assert_fenced(False)

    def test_failure_after_claim_is_fenced(self):
        self.assert_fenced(True)

    def test_concurrent_idempotent_request_delivers_once(self):
        arguments = self.arguments('slow-fixture')
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.workspace('initialize', 'shared-key', **arguments), range(2)))
        self.assertEqual(results[0], results[1])
        self.assertEqual((results[0][0], results[0][1]['status']), (201, 'succeeded'))
        self.assertEqual(len(self.store.list_action_invocations()['items']), 1)


if __name__ == '__main__':
    unittest.main()
