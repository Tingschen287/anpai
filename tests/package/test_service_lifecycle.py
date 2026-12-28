"""Exercise the signed service launcher with real child processes, without opening an app."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import plistlib
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from core.backend import ledger

ROOT = Path(__file__).resolve().parents[2]


class ServiceLauncherFlagTests(unittest.TestCase):
    def test_fallback_port_flag_is_forwarded_only_when_enabled(self):
        spec = importlib.util.spec_from_file_location(
            'service_launch_fallback', ROOT / 'mac/Resources/service-launch.py')
        launcher = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(launcher)
        for extra, expected_flag in ((['--fallback-port'], True), ([], False)):
            argv = ['service-launch.py', '--data-dir', '/tmp/fixture-data',
                    '--port', '18761', *extra]
            with mock.patch.object(launcher, 'signing_arguments', return_value=[]), \
                    mock.patch.object(launcher.os, 'chdir'), \
                    mock.patch.object(launcher.os, 'execv') as execv, \
                    mock.patch.object(launcher.sys, 'argv', argv):
                launcher.main()
            forwarded = execv.call_args.args[1]
            self.assertEqual('--fallback-port' in forwarded, expected_flag)
            self.assertEqual(forwarded[:6], [sys.executable, '-m', 'core.api',
                                             '--data-dir', '/tmp/fixture-data', '--port'])

# This peer makes its initialization observable without accessing service credentials.
# A denied reverse request proves the host has processed its initialize response.
PLUGIN = r'''
import json
import os
from pathlib import Path
import signal
import sys

mode, directory = sys.argv[1:]
directory = Path(directory)
def send(packet):
    print(json.dumps(packet), flush=True)
for line in sys.stdin:
    request = json.loads(line)
    method = request.get('method')
    if method == 'initialize':
        pending = directory / 'pid.pending'
        pending.write_text(str(os.getpid()))
        pending.replace(directory / 'pid')
        if mode == 'initializing':
            signal.pause()
        send({'jsonrpc': '2.0', 'id': request['id'], 'result':
              {'protocol_version': 1, 'capabilities': ['events', 'actions']}})
        send({'jsonrpc': '2.0', 'id': 2000, 'method': 'event.emit', 'params':
              {'source': 'synthetic', 'sender_id': 'fixture', 'raw_text': 'fixture', 'dedupe_key': 'fixture'}})
    elif request.get('id') == 2000 and 'error' in request:
        (directory / 'ready').write_text('ready')
    elif method == 'shutdown':
        (directory / 'shutdown').write_text('shutdown')
        send({'jsonrpc': '2.0', 'id': request['id'], 'result': {'accepted': True}})
        break
'''


@unittest.skipUnless(sys.platform == 'darwin', 'the production launcher verifies macOS code signatures')
class ServiceLauncherLifecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix='p25-app-', dir='/private/tmp')
        cls.addClassCleanup(cls.temp.cleanup)
        cls.app = Path(cls.temp.name) / 'Fixture.app'
        contents = cls.app / 'Contents'
        resources = contents / 'Resources'
        (contents / 'MacOS').mkdir(parents=True)
        resources.mkdir()
        with (contents / 'Info.plist').open('wb') as stream:
            plistlib.dump({'CFBundleIdentifier': 'app.anpai.lifecycle',
                           'CFBundleExecutable': 'Runner', 'CFBundlePackageType': 'APPL'}, stream)
        # The executable is only a signing anchor and is never run.
        shutil.copyfile('/usr/bin/true', contents / 'MacOS/Runner')
        (contents / 'MacOS/Runner').chmod(0o755)
        shutil.copy2(ROOT / 'mac/Resources/service-launch.py', resources / 'service-launch.py')
        for name in ('core', 'contracts', 'plugins'):
            shutil.copytree(ROOT / name, resources / name,
                            ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        subprocess.run(['/usr/bin/codesign', '--force', '--sign', '-', str(cls.app)],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        subprocess.run(['/usr/bin/codesign', '--verify', '--deep', '--strict', str(cls.app)],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        cls.launcher = resources / 'service-launch.py'

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory(prefix='p25-run-', dir='/private/tmp')
        self.addCleanup(self.tempdir.cleanup)
        self.root = Path(self.tempdir.name)
        self.data = self.root / 'data'
        self.plugin = self.data / 'plugins/fixture'
        self.plugin.mkdir(parents=True)
        (self.root / 'home').mkdir()
        self.process = None
        self.log = (self.root / 'service.log').open('w+')
        self.addCleanup(self.log.close)
        self.addCleanup(self.cleanup_processes)

    def cleanup_processes(self):
        if self.process is not None and self.process.poll() is None:
            self.process.kill()
            self.process.wait(timeout=5)
        marker = self.plugin / 'pid'
        if marker.exists():
            pid = int(marker.read_text())
            try:
                if os.getpgid(pid) == pid:
                    os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def install_plugin(self, mode):
        script = self.plugin / 'peer.py'
        script.write_text(PLUGIN)
        manifest = {'id': 'fixture', 'name': 'Synthetic', 'version': '1',
                    'run': [sys.executable, str(script), mode, str(self.plugin)],
                    'activation': ['startup'], 'events': [], 'panels': [],
                    'subscriptions': [], 'permissions': [], 'actions': []}
        raw = json.dumps(manifest).encode()
        (self.plugin / 'manifest.json').write_bytes(raw)
        with ledger(self.data) as store:
            store.register_plugin('fixture', hashlib.sha256(raw).hexdigest(),
                                  enabled=True, declared_permissions=[])

    def available_port(self):
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            return sock.getsockname()[1]

    def launch(self, port, inherited_ignored=False, fallback_port=False):
        command = [sys.executable, str(self.launcher), '--data-dir', str(self.data), '--port', str(port)]
        if fallback_port:
            command.append('--fallback-port')
        if inherited_ignored:
            command = ['/bin/sh', '-c', 'trap "" INT; exec "$@"', 'fixture-parent', *command]
        else:
            restore = 'import os,signal,sys; signal.signal(signal.SIGINT,signal.SIG_DFL); os.execv(sys.argv[1],sys.argv[1:])'
            command = [sys.executable, '-c', restore, *command]
        env = {'HOME': str(self.root / 'home'), 'PATH': '/usr/bin:/bin:/usr/sbin:/sbin',
               'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONNOUSERSITE': '1',
               'ANPAI_CLAUDE_COMMAND': str(self.root / 'nonexistent-cli')}
        self.process = subprocess.Popen(command, cwd=self.root, env=env,
                                        stdout=self.log, stderr=self.log)
        return self.process

    def wait_for(self, predicate, description, timeout=20):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            if self.process.poll() is not None:
                break
            time.sleep(.02)
        self.fail(f"{description}; exit={self.process.poll()}; log={(self.root / 'service.log').read_text()}")

    def start_ready(self, port, inherited_ignored):
        self.launch(port, inherited_ignored)
        def ready():
            for line in (self.root / 'service.log').read_text().splitlines():
                try:
                    if json.loads(line) == {'host': '127.0.0.1', 'port': port}:
                        return True
                except json.JSONDecodeError:
                    pass
            return False
        self.wait_for(ready, 'service did not become ready')

    def assert_released(self, port, pid):
        with self.assertRaises(ProcessLookupError, msg='plugin was not reaped'):
            os.kill(pid, 0)
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(('127.0.0.1', port))

    def stop_and_assert(self, signum, port, pid):
        self.process.send_signal(signum)
        try:
            status = self.process.wait(timeout=12)
        except subprocess.TimeoutExpired:
            self.fail(f'service ignored {signum.name} or did not finish shutdown')
        self.assertEqual(status, 0, f'{signum.name} exit status')
        self.assert_released(port, pid)

    def exercise_plugin(self, mode, inherited_ignored, signum):
        self.install_plugin(mode)
        port = self.available_port()
        self.start_ready(port, inherited_ignored)
        marker = self.plugin / ('ready' if mode == 'running' else 'pid')
        self.wait_for(marker.exists, f'plugin did not reach {mode}')
        pid = int((self.plugin / 'pid').read_text())
        self.stop_and_assert(signum, port, pid)
        if mode == 'running':
            self.assertTrue((self.plugin / 'shutdown').is_file(), 'plugin missed graceful shutdown')

    def test_running_plugin_stops_for_both_signals_and_parent_dispositions(self):
        self.exercise_plugin('running', self.inherited_ignored, self.signum)

    def test_initializing_plugin_is_reaped_for_both_signals_and_parent_dispositions(self):
        self.exercise_plugin('initializing', self.inherited_ignored, self.signum)

    def test_occupied_port_fails_and_releases_data_lock(self):
        with socket.socket() as occupied:
            occupied.bind(('127.0.0.1', 0))
            occupied.listen()
            port = occupied.getsockname()[1]
            self.launch(port)
            self.assertNotEqual(self.process.wait(timeout=15), 0)
        # A failed bind must not strand the data lock or prevent a later clean stop.
        self.start_ready(port, False)
        self.process.send_signal(signal.SIGTERM)
        self.assertEqual(self.process.wait(timeout=12), 0)
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(('127.0.0.1', port))

    def test_fallback_port_announces_actual_port_and_removes_port_file(self):
        port_file = self.data / 'run/port'
        with socket.socket() as occupied:
            occupied.bind(('127.0.0.1', 0))
            occupied.listen()
            port = occupied.getsockname()[1]
            self.launch(port, fallback_port=True)
            found = {}

            def announced():
                for line in (self.root / 'service.log').read_text().splitlines():
                    try:
                        value = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if value.get('host') == '127.0.0.1' and isinstance(value.get('port'), int) \
                            and value['port'] != port:
                        found.update(value)
                        return True
                return False

            self.wait_for(announced, 'fallback service did not become ready')
            actual = found['port']
            self.assertEqual(port_file.read_text(), f'{actual}\n')
            self.assertEqual(port_file.stat().st_mode & 0o777, 0o600)
            self.process.send_signal(signal.SIGTERM)
            self.assertEqual(self.process.wait(timeout=12), 0)
            self.assertFalse(port_file.exists())
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(('127.0.0.1', actual))


def _variant(name, inherited_ignored, signum):
    def test(self):
        self.inherited_ignored, self.signum = inherited_ignored, signum
        getattr(self, name)()
    return test


# Separate methods keep each signal/disposition combination independently reported.
for _name in ('test_running_plugin_stops_for_both_signals_and_parent_dispositions',
              'test_initializing_plugin_is_reaped_for_both_signals_and_parent_dispositions'):
    _method = getattr(ServiceLauncherLifecycleTests, _name)
    setattr(ServiceLauncherLifecycleTests, '_' + _name, _method)
    delattr(ServiceLauncherLifecycleTests, _name)
    for _ignored in (False, True):
        for _signal in (signal.SIGINT, signal.SIGTERM):
            _suffix = ('ignored' if _ignored else 'foreground') + '_' + _signal.name.lower()
            setattr(ServiceLauncherLifecycleTests, _name + '_' + _suffix,
                    _variant('_' + _name, _ignored, _signal))


if __name__ == '__main__':
    unittest.main()
