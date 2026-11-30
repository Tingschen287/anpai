"""I2: a fresh install has one default supervisor; restarts, existing bots and test mode never
add another. Ledger-level rules here, plus the real `python -m core.api` entry over HTTP."""
import http.client
import json
import os
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

from core.backend import Backend, Connector, ledger, seed

from core.testing.safe_temp import test_directory

ROOT = Path(__file__).resolve().parents[3]
BOT = {'name': 'lead', 'avatar': 'L', 'type': 'lead', 'mode': 'resident', 'studio': 'm1',
       'brief': 'm1/brief.md', 'executors': [{'cli': 'claude-code', 'model': 'sonnet', 'effort': 'low'}],
       'listen': {'version': 1, 'rules': []}, 'trust': 'owner'}


class LedgerSeedTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.open()

    def open(self):
        self.store = ledger(self.dir)
        self.addCleanup(self.store.close)
        self.backend = Backend(self.store, self.dir, {'claude-code': Connector()})

    def bots(self):
        return self.backend.handle('get_bots', {}, {}, None, {})[1]['items']

    def test_first_start_creates_one_default_supervisor(self):  # 01, I2
        created = seed.ensure(self.store)
        self.assertEqual([b['id'] for b in self.bots()], [created['id']])
        self.assertEqual((created['name'], created['avatar'], created['type']), ('主管', '主', 'supervisor'))
        self.assertEqual((created['mode'], created['version'], created['trust']), ('resident', 1, 'owner'))
        self.assertEqual(created['executors'], [{'cli': 'claude-code', 'model': 'sonnet', 'effort': 'low'}])
        self.assertEqual(created['listen'], {'version': 1, 'rules': []})
        self.assertEqual((created['studio'], created['brief']), ('.', 'brief.md'))
        self.assertEqual(self.store.get_bot(created['id'], 1)['version'], 1)  # version 1, like POST /v1/bots
        self.assertEqual(self.backend.events.snapshot()['objects']['bots'], [created])

    def test_restart_does_not_create_a_second_supervisor(self):  # I2
        created = seed.ensure(self.store)
        self.store.close()
        self.open()
        self.assertIsNone(seed.ensure(self.store))
        self.assertEqual([b['id'] for b in self.bots()], [created['id']])

    def test_existing_bot_is_left_alone(self):  # I2
        made = self.backend.handle('post_bots', {}, {}, BOT, {'Idempotency-Key': uuid.uuid4().hex})[1]
        self.assertIsNone(seed.ensure(self.store))
        self.assertEqual(self.bots(), [made])


class ServiceSeedTests(unittest.TestCase):
    """The real entry point: seeding is wired in core/api/__main__.py, not in backend.start()."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=test_directory('/private/tmp' if sys.platform == 'darwin' else None))
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / 'ws').mkdir()

    def launch(self, data, *extra, env=None):
        proc = subprocess.Popen([sys.executable, '-B', '-m', 'core.api', '--data-dir', str(data),
                                 '--workspace', str(self.root / 'ws'), '--port', '0', *extra],
                                cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                                env={**os.environ, **(env or {})})
        self.addCleanup(proc.stdout.close)
        self.addCleanup(lambda: proc.poll() is None and (proc.kill(), proc.wait()))
        return proc, json.loads(proc.stdout.readline())

    def request(self, data, address, method, path, body=None):
        conn = http.client.HTTPConnection(address['host'], address['port'], timeout=10)
        headers = {'Authorization': 'Bearer ' + (data / 'run/token').read_text().strip()}
        if method != 'GET':
            headers['Idempotency-Key'] = uuid.uuid4().hex
        try:
            conn.request(method, path, None if body is None else json.dumps(body), headers)
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def stop(self, proc):
        proc.terminate()
        self.assertEqual(proc.wait(10), 0)

    def test_fresh_install_keeps_the_default_supervisor_and_checks_its_connector(self):  # I2
        data = self.root / 'data'
        proc, address = self.launch(data, '--claude-command', sys.executable)
        status, found = self.request(data, address, 'GET', '/v1/bots')
        self.assertEqual((status, [b['name'] for b in found['items']]), (200, ['主管']))
        # An installed executable is insufficient to certify supervisor restrictions.
        status, refusal = self.request(data, address, 'POST', '/v1/sessions',
                                       {'bot_id': found['items'][0]['id'], 'workdir': found['items'][0]['studio']})
        self.assertEqual((status, refusal['error']['code']), (403, 'FORBIDDEN'))
        self.assertEqual(self.request(data, address, 'GET', '/v1/sessions')[1]['items'], [])
        self.stop(proc)
        proc, address = self.launch(data, '--claude-command', sys.executable)
        status, again = self.request(data, address, 'GET', '/v1/bots')
        self.assertEqual((status, [b['id'] for b in again['items']]), (200, [found['items'][0]['id']]))
        self.stop(proc)

    def test_test_mode_does_not_seed(self):  # I2: acceptance fixtures bring their own bots
        data, config = self.root / 'data', self.root / 'test-config.json'
        config.write_text(json.dumps({'fake': {'default': {'steps': [{'text': 'fake reply\n'},
                                                                  {'result': 'success'}]}}}))
        proc, address = self.launch(data, '--test-config', str(config), env={'ANPAI_TEST_MODE': '1'})
        status, found = self.request(data, address, 'GET', '/v1/bots')
        self.assertEqual((status, found['items']), (200, []))
        self.stop(proc)


if __name__ == '__main__':
    unittest.main()
