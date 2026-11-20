"""The MS control fixture is unavailable in a fresh, non-test service."""

import http.client
import json
import os
from pathlib import Path
import select
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[3]


class ProductionSurfaceTests(unittest.TestCase):
    def test_ms_control_is_not_exposed(self):
        tmp = tempfile.TemporaryDirectory(prefix='ms-prod-', dir='/private/tmp' if sys.platform == 'darwin' else None)
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        home, work, fakebin = root / 'home', root / 'workspace', root / 'bin'
        for directory in (home, work, fakebin):
            directory.mkdir(mode=0o700)

        # The production connector discovery checks locations outside HOME too.
        # Executable stubs are first in PATH and refuse all operations.
        names = {'claude': '.local/bin', 'codex': '.local/bin',
                 'grok': '.grok/bin', 'kimi': '.kimi-code/bin'}
        for name in names:
            stub = fakebin / name
            stub.write_text('#!/bin/sh\nexit 125\n', encoding='ascii')
            stub.chmod(0o700)
        env = {'HOME': str(home), 'TMPDIR': str(root), 'LC_ALL': 'C',
               'PATH': str(fakebin) + ':/usr/bin:/bin:/usr/sbin:/sbin',
               'PYTHONDONTWRITEBYTECODE': '1'}

        # Check both product lookup paths before starting the isolated service.
        from core.connectors.service import CLIProbe
        from core.connectors.wiring import _command, _search_directories
        with patch.dict(os.environ, env, clear=True):
            for name, directory in names.items():
                expected = str(fakebin / name)
                self.assertEqual(_command(name, directory), (expected,))
                self.assertEqual(CLIProbe(name, name, _search_directories(directory))._find()[0], expected)

        data = root / 'data'
        argv = [sys.executable, '-B', '-m', 'core.api', '--data-dir', str(data),
                '--runtime-dir', str(data / 'run'), '--workspace', str(work), '--port', '0']
        proc = subprocess.Popen(argv, cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                text=True, start_new_session=True)

        def stop():
            try:
                if proc.poll() is None:
                    proc.terminate()
                try:
                    proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
                    self.fail('isolated service did not terminate')
            finally:
                proc.stdout.close()

        self.addCleanup(stop)
        ready, _, _ = select.select([proc.stdout], [], [], 15)
        self.assertTrue(ready, 'isolated service did not start')
        line = proc.stdout.readline()
        self.assertTrue(line, 'isolated service exited before startup')
        port = json.loads(line)['port']
        token = (data / 'run/token').read_text(encoding='ascii').strip()

        def request(method, path, body=None):
            conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
            headers = {'Authorization': 'Bearer ' + token}
            if body is not None:
                headers.update({'Content-Type': 'application/json', 'Idempotency-Key': 'ms-production-probe'})
            try:
                conn.request(method, path, None if body is None else json.dumps(body), headers)
                response = conn.getresponse()
                return response.status, json.loads(response.read())
            finally:
                conn.close()

        status, _ = request('GET', '/v1/status')
        self.assertEqual(status, 200)
        # MS uses the test-only Unix control socket, never an HTTP test route.
        for path in ('/v1/test/ms', '/v1/testing/ms'):
            with self.subTest(path=path):
                code, value = request('POST', path, {'op': 'ms', 'cmd': 'launches'})
                self.assertEqual(code, 404)
                self.assertEqual(value.get('error', {}).get('code'), 'NOT_FOUND')
        control = data / 'run/test/control.sock'
        self.assertFalse(control.exists())
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            with self.assertRaises(FileNotFoundError):
                client.connect(str(control))


if __name__ == '__main__':
    unittest.main()
