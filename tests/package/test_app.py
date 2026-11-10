"""Test the delivered app with no development environment or repository import path."""
import base64
import hashlib
import http.client
import json
import os
from pathlib import Path
import plistlib
import signal
import socket
import subprocess
import tempfile
import time
import unittest
import uuid

APP = os.environ.get('ANPAI_PACKAGE_TEST_APP')


@unittest.skipUnless(APP, 'run tests/package/check-app.sh with a built .app')
class PackagedAppTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='anpai-package-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.data = self.root / 'data with spaces'
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            self.port = sock.getsockname()[1]
        self.env = {'HOME': str(Path.home()), 'PATH': '/usr/bin:/bin:/usr/sbin:/sbin',
                    'ANPAI_DATA_DIR': str(self.data), 'ANPAI_API_PORT': str(self.port),
                    'ANPAI_PACKAGE_TEST_MODE': '1'}
        self.processes = []
        self.addCleanup(self.cleanup_processes)
        self.addCleanup(self.cleanup_driver_processes)

    def cleanup_driver_processes(self):
        pids = self.root / 'app-pids'
        if not pids.exists():
            return
        executable = str(Path(APP) / 'Contents/MacOS/Anpai')
        children = list(map(int, pids.read_text().splitlines()))
        def still_app(pid):
            result = subprocess.run(['/bin/ps', '-p', str(pid), '-o', 'command='], capture_output=True, text=True)
            return result.returncode == 0 and result.stdout.strip() == executable
        for pid in children:
            if still_app(pid):
                try:
                    os.kill(pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline and any(still_app(pid) for pid in children):
            time.sleep(.1)
        for pid in children:
            if still_app(pid):
                os.kill(pid, signal.SIGKILL)

    def cleanup_processes(self):
        for process, log in reversed(self.processes):
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=3)
            log.close()

    def spawn(self, env=None, app=APP):
        log = tempfile.TemporaryFile(mode='w+t', encoding='utf-8')
        process = subprocess.Popen([str(Path(app) / 'Contents/MacOS/Anpai')], cwd=self.root,
                                   env=env or self.env, stdout=log, stderr=log)
        self.processes.append((process, log))
        return process, log

    def launch(self):
        return self.await_ready(*self.spawn())

    def await_ready(self, process, log):
        deadline = time.monotonic() + 35
        while time.monotonic() < deadline:
            log.seek(0)
            text = log.read()
            if 'Anpai service ready:' in text:
                return process, text
            if process.poll() is not None:
                self.fail(f'App exited {process.returncode}: {text}')
            time.sleep(.15)
        self.fail(f'App did not become ready: {text}')

    def request(self, method, path, body=None):
        token = (self.data / 'run/token').read_text().strip()
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=3)
        headers = {'Authorization': 'Bearer ' + token}
        if body is not None:
            headers.update({'Content-Type': 'application/json', 'Idempotency-Key': uuid.uuid4().hex})
            body = json.dumps(body).encode()
        try:
            conn.request(method, path, body, headers)
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def websocket_handshake(self):
        status, snapshot = self.request('GET', '/v1/snapshot')
        self.assertEqual(status, 200)
        token = (self.data / 'run/token').read_text().strip()
        key = base64.b64encode(os.urandom(16)).decode()
        request = (f'GET /v1/stream?epoch={snapshot["epoch"]}&after={snapshot["high_watermark"]} HTTP/1.1\r\n'
                   f'Host: 127.0.0.1:{self.port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
                   f'Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\nAuthorization: Bearer {token}\r\n\r\n')
        with socket.create_connection(('127.0.0.1', self.port), timeout=3) as sock:
            sock.sendall(request.encode())
            result = b''
            while b'\r\n\r\n' not in result:
                block = sock.recv(4096)
                self.assertTrue(block)
                result += block
        expected = base64.b64encode(hashlib.sha1((key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest())
        self.assertTrue(result.startswith(b'HTTP/1.1 101 '), result)
        self.assertIn(b'Sec-WebSocket-Accept: ' + expected, result)

    def service_pid(self):
        result = subprocess.run(['/usr/sbin/lsof', '-nP', f'-iTCP:{self.port}', '-sTCP:LISTEN', '-Fpn'],
                                text=True, capture_output=True, check=True)
        lines = result.stdout.splitlines()
        pids = [int(line[1:]) for line in lines if line.startswith('p')]
        listeners = [line[1:] for line in lines if line.startswith('n')]
        self.assertEqual(len(pids), 1)
        self.assertEqual(listeners, [f'127.0.0.1:{self.port}'])
        return pids[0]

    def stop(self, process):
        process.send_signal(signal.SIGTERM)
        self.assertEqual(process.wait(timeout=10), 0)

    def test_bundle_contents_and_signature(self):
        app = Path(APP)
        with (app / 'Contents/Info.plist').open('rb') as stream:
            info = plistlib.load(stream)
        self.assertEqual(info['AnpaiPythonPath'], '~/.local/bin/python3.12')
        for name in ('core/api/__main__.py', 'contracts/openapi.json', 'contracts/store.sql', 'bin/anpai'):
            self.assertTrue((app / 'Contents/Resources' / name).is_file(), name)
        subprocess.run(['/usr/bin/codesign', '--verify', '--deep', '--strict', str(app)], check=True)

    def test_01_clean_launch_reopen_and_quit(self):
        first, text = self.launch()
        self.assertIn('ready: started', text)
        self.assertEqual(self.request('GET', '/v1/status')[1]['service'], 'anpai')
        self.websocket_handshake()
        pid = self.service_pid()
        bot = {'name': 'package-test', 'avatar': 'P', 'type': 'test', 'mode': 'resident',
               'executors': [{'cli': 'fake', 'model': 'fixture', 'effort': 'low'}], 'studio': 'm1',
               'brief': 'm1/brief.md', 'listen': {'version': 1, 'rules': []}, 'trust': 'owner'}
        status, saved = self.request('POST', '/v1/bots', bot)
        self.assertEqual(status, 201)
        epoch = (self.data / 'ledger.epoch').read_text()
        second, text = self.launch()
        self.assertIn('ready: existing', text)
        self.assertEqual(self.service_pid(), pid)
        self.assertEqual(self.request('GET', '/v1/bots/' + saved['id'])[1], saved)
        self.assertEqual((self.data / 'ledger.epoch').read_text(), epoch)
        # Run the repository's actual acceptance case using a real, isolated app driver.
        repo = Path(__file__).resolve().parents[2]
        config = self.root / 'acceptance.json'
        config.write_text(json.dumps({'isolated': True, 'base_url': f'http://127.0.0.1:{self.port}',
                                      'token_file': str(self.data / 'run/token'),
                                      'db': str(self.data / 'ledger.sqlite3'), 'timeout': 40,
                                      'control_argv': [str(Path.home() / '.local/bin/python3.12'),
                                                       str(repo / 'tests/package/acceptance-01-driver.py')]}))
        acceptance_env = {**self.env, 'ANPAI_M1_CONFIG': str(config), 'ANPAI_PACKAGE_TEST_APP': APP,
                          'ANPAI_PACKAGE_RUN_DIR': str(self.root), 'PYTHONDONTWRITEBYTECODE': '1'}
        acceptance = subprocess.run([str(Path.home() / '.local/bin/python3.12'), '-m', 'unittest', 'discover',
                                     '-s', 'tests/acceptance/m1', '-k', 'test_01_app_starts_one_service', '-v'],
                                    cwd=repo, env=acceptance_env, text=True, capture_output=True, timeout=100)
        self.assertEqual(acceptance.returncode, 0, acceptance.stdout + acceptance.stderr)
        cli_env = {**self.env, 'ANPAI_BASE_URL': f'http://127.0.0.1:{self.port}'}
        cli = subprocess.run([str(Path(APP) / 'Contents/Resources/bin/anpai'), 'status'], cwd=self.root,
                             env=cli_env, text=True, capture_output=True, timeout=10, check=True)
        self.assertEqual(json.loads(cli.stdout)['service'], 'anpai')
        self.stop(second)
        self.assertEqual(self.service_pid(), pid)
        self.assertEqual(self.request('GET', '/v1/status')[0], 200)
        self.stop(first)
        with self.assertRaises((ConnectionError, OSError)):
            self.request('GET', '/v1/status')
        third, _ = self.launch()
        self.assertEqual(self.request('GET', '/v1/bots/' + saved['id'])[1], saved)
        self.assertEqual((self.data / 'ledger.epoch').read_text(), epoch)
        self.stop(third)

    def test_competing_launches_and_different_directory(self):
        first = self.spawn()
        second = self.spawn()
        a, text_a = self.await_ready(*first)
        b, text_b = self.await_ready(*second)
        self.assertEqual(sum('ready: started' in text for text in (text_a, text_b)), 1)
        self.assertEqual(sum('ready: existing' in text for text in (text_a, text_b)), 1)
        owner, guest = (a, b) if 'ready: started' in text_a else (b, a)
        pid = self.service_pid()
        other_data = self.root / 'other-data'
        conflict, log = self.spawn({**self.env, 'ANPAI_DATA_DIR': str(other_data)})
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            log.seek(0)
            text = log.read()
            if 'Anpai service error:' in text:
                break
            self.assertIsNone(conflict.poll(), text)
            time.sleep(.1)
        else:
            self.fail('occupied port was not reported: ' + text)
        self.assertNotIn('Anpai service ready:', text)
        self.assertEqual(self.service_pid(), pid)
        self.assertEqual(self.request('GET', '/v1/status')[0], 200)
        self.stop(conflict)
        self.stop(guest)
        self.assertEqual(self.service_pid(), pid)
        self.stop(owner)

    def test_missing_python_reports_error(self):
        copy = self.root / 'Anpai.app'
        subprocess.run(['/usr/bin/ditto', APP, str(copy)], check=True)
        plist = copy / 'Contents/Info.plist'
        with plist.open('rb') as stream:
            info = plistlib.load(stream)
        info['AnpaiPythonPath'] = str(self.root / 'missing-python3.12')
        with plist.open('wb') as stream:
            plistlib.dump(info, stream)
        subprocess.run(['/usr/bin/codesign', '--force', '--sign', '-', str(copy)], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        process, log = self.spawn(app=copy)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            log.seek(0)
            text = log.read()
            if 'Anpai service error:' in text:
                break
            self.assertIsNone(process.poll(), text)
            time.sleep(.1)
        else:
            self.fail('missing interpreter was not reported: ' + text)
        self.assertIn('Python 3.12', text)
        self.assertIn(str(self.root / 'missing-python3.12'), text)
        self.assertFalse((self.data / 'run/token').exists())
        self.stop(process)
