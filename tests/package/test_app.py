"""Check the delivered bundle and service without executing its GUI binary."""
import http.client
import json
import os
from pathlib import Path
import plistlib
import socket
import subprocess
import tempfile
import time
import unittest
import uuid

from core.testing.m4_graph_ready import PARENT, write_project

APP = os.environ.get('ANPAI_PACKAGE_TEST_APP')


@unittest.skipUnless(APP, 'run tests/package/check-app.sh with a built .app')
class PackagedAppTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='anpai-pkg-', dir='/private/tmp')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.data = self.root / 'data with spaces'
        self.app = Path(APP)
        self.resources = self.app / 'Contents/Resources'
        with (self.app / 'Contents/Info.plist').open('rb') as stream:
            self.info = plistlib.load(stream)
        python = self.info['AnpaiPythonPath']
        self.python = Path.home() / python[2:] if python.startswith('~/') else Path(python)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            self.port = sock.getsockname()[1]
        self.env = {'HOME': str(Path.home()), 'PATH': '/usr/bin:/bin:/usr/sbin:/sbin',
                    'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONNOUSERSITE': '1',
                    'ANPAI_DATA_DIR': str(self.data), 'ANPAI_API_PORT': str(self.port),
                    'ANPAI_BASE_URL': f'http://127.0.0.1:{self.port}'}
        bin_dir = self.root / 'bin'
        bin_dir.mkdir()
        for name, banner in (('kimi', 'fixture-version'), ('opencode', 'opencode v2.6.6')):
            fixture = bin_dir / name
            fixture.write_text('#!/bin/sh\nif [ "$1" = "--version" ]; then\n'
                               f'  printf "%s\\n" "{banner}"\n  exit 0\nfi\nexit 99\n', encoding='utf-8')
            fixture.chmod(0o700)
        self.env['PATH'] = str(bin_dir) + ':' + self.env['PATH']
        self.env['ANPAI_CLAUDE_COMMAND'] = str(bin_dir / 'missing-claude')
        self.processes = []
        self.addCleanup(self.cleanup_processes)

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

    def spawn(self, extra_env=None):
        log = tempfile.TemporaryFile(mode='w+t', encoding='utf-8')
        process = subprocess.Popen([str(self.python), str(self.resources / 'service-launch.py'),
                                    '--data-dir', str(self.data), '--port', str(self.port)],
                                   cwd=self.root, env={**self.env, **(extra_env or {})},
                                   stdout=log, stderr=log)
        self.processes.append((process, log))
        return process, log

    def launch(self, extra_env=None):
        process, log = self.spawn(extra_env)
        deadline = time.monotonic() + 30
        text = ''
        while time.monotonic() < deadline:
            log.seek(0)
            text = log.read()
            for line in text.splitlines():
                try:
                    address = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if address == {'host': '127.0.0.1', 'port': self.port}:
                    return process
            if process.poll() is not None:
                self.fail(f'service exited {process.returncode}: {text}')
            time.sleep(.1)
        self.fail('service did not become ready: ' + text)

    def stop(self, process):
        process.terminate()
        self.assertEqual(process.wait(timeout=10), 0)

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

    def test_bundle_structure_plist_and_signature(self):
        self.assertEqual(self.info['CFBundleIdentifier'], 'app.anpai.mac')
        self.assertEqual(self.info['CFBundleExecutable'], 'Anpai')
        self.assertEqual(self.info['CFBundlePackageType'], 'APPL')
        self.assertEqual(self.info['AnpaiPythonPath'], '~/.local/bin/python3.12')
        self.assertTrue(os.access(self.app / 'Contents/MacOS/Anpai', os.X_OK))
        for name in ('service-launch.py', 'core/api/__main__.py', 'core/identity/mac_peer.py',
                     'contracts/openapi.json', 'contracts/store.sql', 'bin/anpai', 'libexec/anpai'):
            self.assertTrue((self.resources / name).is_file(), name)
        subprocess.run(['/usr/bin/codesign', '--verify', '--deep', '--strict', str(self.app)], check=True)

        # An agent may run the delivered CLI in a fresh home with only system tools.
        home = self.root / 'empty home'
        home.mkdir()
        command = [str(self.resources / 'bin/anpai'), 'memory', '--help']
        isolated = {'HOME': str(home), 'PATH': '/usr/bin:/bin', 'PYTHONPATH': str(Path.cwd())}
        result = subprocess.run(command, cwd=self.root, env=isolated, check=True,
                                text=True, capture_output=True, timeout=10)
        self.assertIn('usage:', result.stdout)
        pinned = Path((self.resources / 'libexec/python-path').read_text().strip())
        self.assertEqual(pinned, pinned.resolve(strict=True))
        self.assertFalse(pinned.is_relative_to(Path(__file__).resolve().parents[2]))
        self.assertFalse(pinned.is_relative_to(home))
        workspace = self.resources / 'plugins/workspace'
        for name in ('manifest.json', 'plugin.py', 'initialize.py', 'health.py',
                     'health_rules.py', 'skeleton/.gitignore', 'skeleton/00.projects/INDEX.md'):
            self.assertTrue((workspace / name).is_file(), name)

    def test_bundle_discovers_schedule_as_builtin(self):
        for name in ('manifest.json', 'plugin.py'):
            self.assertTrue((self.resources / 'plugins/schedule' / name).is_file(), name)
        script = """
import sys
from pathlib import Path

sys.path.insert(0, str(Path.cwd()))
from core.backend import Backend, ledger

data = Path(sys.argv[1])
with ledger(data) as store:
    backend = Backend(store, data)
    try:
        backend.m3.start()
        assert backend.m3.is_schedule_builtin(), 'packaged schedule was not discovered as built-in'
    finally:
        backend.close()
"""
        subprocess.run([str(self.python), '-I', '-B', '-c', script, str(self.data)],
                       cwd=self.resources, env=self.env, check=True)

    def test_bundle_graph_emits_ready_node_from_packaged_controller(self):
        for file in ('plugins/graph/manifest.json', 'plugins/graph/plugin.py',
                     'project-control/projectctl.py', 'project-control/vendor/yaml/__init__.py',
                     'project-control/schemas/work-graph.schema.json'):
            self.assertTrue((self.resources / file).is_file(), file)
        project_id = 'package-graph'
        project = self.data / project_id
        write_project(project, project_id)
        config = self.data / 'plugins/graph/projects.json'
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({project_id: project_id}), encoding='utf-8')
        script = """
import json
from pathlib import Path
import runpy
import sys
import time

sys.path.insert(0, str(Path.cwd()))
from core.backend import Backend, ledger

project, node = sys.argv[1:]
controller = Path.cwd() / 'project-control/projectctl.py'
sys.path.insert(0, str(controller.parent / 'vendor'))
try:
    main = runpy.run_path(str(controller))['main']
    sys.argv = [str(controller), '--project', project, 'init', '--actor', 'package-fixture']
    assert main() == 0
finally:
    sys.path.pop(0)

data = Path(project).parent
with ledger(data) as store:
    store.register_principal('local', 'human', 'mac_signed')
    store.register_owner('local')
    backend = Backend(store, data)
    try:
        backend.m3.start()
        assert backend.m3.graph_builtin is backend.m3.host.connections['graph']
        _, graph = backend.handle('get_v1_plugins_id', {'id': 'graph'}, {}, None, {})
        backend.handle('patch_v1_plugins_id', {'id': 'graph'}, {},
                       {'enabled': True, 'grants': ['events.emit']},
                       {'If-Match': f'"{graph["revision"]}"', 'Idempotency-Key': 'bundle-enable-graph'})
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            _, listing = backend.handle('get_events', {}, {}, None, {})
            events = [row for row in listing['items'] if row['source'] == 'graph']
            if events:
                break
            time.sleep(.05)
        else:
            status = data / 'plugins/graph/scan-status.json'
            raise AssertionError(status.read_text() if status.exists() else 'Graph did not scan')
        [event] = events
        assert event['dedupe_key'] == f'node.ready:{Path(project).name}:{node}', event
        assert json.loads(backend.intake.event_text(event)) == {
            'kind': 'node.ready', 'graph_ref': {'project': Path(project).name, 'node': node},
        }
    finally:
        backend.close()
"""
        subprocess.run([str(self.python), '-I', '-B', '-S', '-c', script, str(project), PARENT],
                       cwd=self.resources, env=self.env, check=True, timeout=25)

    def test_service_status_and_data_survive_restart(self):
        # Hostile inherited signer settings must not override the signed app's identity.
        first = self.launch({'ANPAI_SIGNER_BUNDLE_ID': 'wrong.app', 'ANPAI_SIGNER_TEAM_ID': 'BAD',
                             'ANPAI_SIGNER_TEST_ANCHOR': 'bad', 'PYTHONDONTWRITEBYTECODE': ''})
        display = subprocess.run(['/usr/bin/codesign', '--display', '--verbose=4', str(self.app)],
                                 check=True, text=True, capture_output=True)
        fields = dict(line.split('=', 1) for line in display.stderr.splitlines() if '=' in line)
        command = subprocess.run(['/bin/ps', '-p', str(first.pid), '-o', 'command='],
                                 check=True, text=True, capture_output=True).stdout
        self.assertIn('--signer-bundle-id ' + self.info['CFBundleIdentifier'], command)
        if fields.get('TeamIdentifier') not in (None, 'not set'):
            self.assertIn('--signer-team-id ' + fields['TeamIdentifier'], command)
        else:
            self.assertIn('--signer-test-anchor adhoc:' + fields['CDHash'], command)
        self.assertEqual(self.request('GET', '/v1/status')[1]['service'], 'anpai')
        status, listing = self.request('GET', '/v1/connectors')
        self.assertEqual(status, 200)
        connectors = {item['id']: item for item in listing['items']}
        self.assertEqual(set(connectors), {'claude-code', 'acp', 'antigravity', 'codex', 'grok', 'opencode'})
        self.assertIn('unavailable_reason', connectors['claude-code'])
        self.assertTrue(connectors['acp']['capabilities']['stream_json'])
        self.assertEqual(connectors['opencode']['version'], '2.6.6')
        self.assertTrue(connectors['opencode']['capabilities']['stream_json'])
        bot = {'name': 'package-test', 'avatar': 'P', 'type': 'test', 'mode': 'resident',
               'executors': [{'cli': 'acp', 'model': 'fixture', 'effort': 'default'}], 'studio': 'm1',
               'brief': 'm1/brief.md', 'listen': {'version': 1, 'rules': []}, 'trust': 'owner'}
        status, saved = self.request('POST', '/v1/bots', bot)
        self.assertEqual(status, 201)
        epoch = (self.data / 'ledger.epoch').read_text()
        self.stop(first)
        second = self.launch()
        self.assertEqual(self.request('GET', '/v1/status')[0], 200)
        self.assertEqual(self.request('GET', '/v1/bots/' + saved['id'])[1], saved)
        self.assertEqual((self.data / 'ledger.epoch').read_text(), epoch)
        self.stop(second)
        subprocess.run(['/usr/bin/codesign', '--verify', '--deep', '--strict', str(self.app)], check=True)


class CheckAppShellTests(unittest.TestCase):
    def test_missing_bundle_path_is_reported_under_bash_u(self):
        with tempfile.TemporaryDirectory(prefix='anpai missing ') as directory:
            missing = str(Path(directory) / '不存在.app')
            script = Path(__file__).resolve().parent / 'check-app.sh'
            result = subprocess.run(['/bin/bash', str(script), missing], text=True, capture_output=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn(missing, result.stderr)
        self.assertNotIn('unbound variable', result.stderr)


if __name__ == '__main__':
    unittest.main()
