"""The `cli_roots` test-control option registers fake CLI HOMEs inside the fixture and nowhere else."""
import json
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
import uuid

from core.distribute import rules
from core.testing.control import call

RULE = 'Synthetic managed rule.\n'


class CliRootsControlTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='p11-', dir='/tmp'))).resolve()
        self.data = self.root / 'data'
        workspace = self.root / 'workspace'
        workspace.mkdir()
        config = self.root / 'config.json'
        config.write_text(json.dumps({'m5': {'fixture_root': str(self.root)}}), encoding='utf-8')
        env = {'HOME': str(self.root), 'PATH': '/usr/bin:/bin', 'PYTHONDONTWRITEBYTECODE': '1', 'ANPAI_TEST_MODE': '1'}
        args = [sys.executable, '-B', '-m', 'core.api', '--data-dir', str(self.data), '--workspace', str(workspace),
                '--port', '0', '--test-config', str(config)]
        process = subprocess.Popen(args, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

        def stop():
            if process.poll() is None:
                process.terminate()
            try:
                process.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate(timeout=5)
                raise

        self.addCleanup(stop)
        self.assertTrue(select.select([process.stdout], [], [], 15)[0], 'service startup timed out')
        address = process.stdout.readline()
        if not address:
            self.fail(process.communicate(timeout=5)[1])
        self.base = f"http://{json.loads(address)['host']}:{json.loads(address)['port']}"
        self.token = (self.data / 'run/token').read_text().strip()
        self.control = self.data / 'run/test/control.sock'

    def command(self, cmd, **values):
        return call(self.control, {'op': 'm5', 'cmd': cmd, **values})

    def http(self, method, path, payload=None):
        headers = {'Authorization': 'Bearer ' + self.token, 'Idempotency-Key': uuid.uuid4().hex,
                   'Content-Type': 'application/json'}
        request = urllib.request.Request(self.base + path, data=None if payload is None else json.dumps(payload).encode(),
                                         headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=5) as result:
                return result.status, json.load(result)
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, json.load(exc)

    def test_cli_roots_registers_only_directories_inside_the_fixture_and_feeds_sync(self):
        home = self.root / 'cli/claude'
        home.mkdir(parents=True)
        self.assertEqual(self.command('configure', cli_roots={'claude': str(home)})['enabled'], True)
        self.assertEqual(self.command('configure', cli_roots={})['enabled'], True)
        with tempfile.TemporaryDirectory() as external:
            (self.root / 'outside').symlink_to(external)
            for bad in ({'claude': str(self.root / 'data')}, {'claude': str(self.root / 'missing')}, {'claude': 'relative/cli'},
                        {'claude': str(external)}, {'claude': str(self.root / 'outside')}, {'claude': str(self.root)},
                        {'': str(home)}, {'claude': 1}, {'claude': None}, ['claude'], 'claude'):
                self.assertFalse(self.command('configure', cli_roots=bad)['ok'], bad)
        self.assertFalse((home / '.claude/CLAUDE.md').exists())
        status, ref = self.http('POST', '/v1/content', {'text': RULE, 'media_type': 'text/plain'})
        self.assertEqual(status, 201)
        status, item = self.http('POST', '/v1/distribution', {'kind': 'rule', 'source': ref, 'targets': ['claude'], 'enabled': True})
        self.assertEqual(status, 201)
        status, receipt = self.http('POST', '/v1/distribution/sync')
        self.assertEqual((status, receipt['passed'], receipt['issues']), (201, False, ['unregistered:claude:rule']))
        self.assertFalse((home / '.claude').exists())
        codex = self.root / 'cli/codex'
        codex.mkdir()
        self.assertEqual(self.command('configure', cli_roots={'claude': str(home), 'codex': str(codex)})['enabled'], True)
        status, receipt = self.http('POST', '/v1/distribution/sync')
        self.assertEqual((status, receipt['passed'], receipt['issues']), (201, True, []))
        self.assertEqual((home / '.claude/CLAUDE.md').read_bytes(), rules.block(RULE.encode()))
        self.assertEqual(list(codex.iterdir()), [])
        status, checkup = self.http('GET', '/v1/distribution/check')
        self.assertEqual((status, checkup['passed'], checkup['issues']), (200, True, []))


if __name__ == '__main__':
    unittest.main()
