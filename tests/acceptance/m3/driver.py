"""M3 headless driver. Reuses the M1 fixture and never starts an App window.

The service process gets an isolated HOME, LC_ALL=C, and no ambient credential
variables. Synthetic plugin processes are reaped here: the host starts them in
their own session, so stopping the service does not collect them.
"""
from datetime import datetime
import importlib.util
import json
import os
from pathlib import Path
import shlex
import signal
import shutil
import subprocess
import sys
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
M1 = HERE.parent / 'm1'

_spec = importlib.util.spec_from_file_location('anpai_m1_driver', M1 / 'driver.py')
m1 = importlib.util.module_from_spec(_spec)
sys.modules['anpai_m1_driver'] = m1
_spec.loader.exec_module(m1)

PLUGIN_MARK = 'core/testing/synthetic_plugin.py'


def configure(root, point):
    """Isolated data dir, quiet fake connector, and this driver as the control process."""
    root = Path(root)
    cfg = m1.configure(root, point, str(root / 'calls.jsonl'))
    bundled = root / 'data/plugins/dingtalk'
    shutil.copytree(m1.ROOT / 'plugins/dingtalk', bundled,
                    ignore=shutil.ignore_patterns('data', '__pycache__'))
    manifest = json.loads((bundled / 'manifest.json').read_text())
    manifest['run'] = ['/usr/bin/env', 'LC_ALL=C', sys.executable, *manifest['run'][1:]]
    if point == '10':
        # Bind the audit launcher BEFORE first product discovery/manifest hashing.
        manifest['run'][3:3] = [str(m1.ROOT / 'core/testing/plugin_audit.py'),
                               str(root / 'data/run/test/m3/plugin-audit.jsonl')]
    m1.dump(bundled / 'manifest.json', manifest)
    (root / 'workspace/m3').mkdir(parents=True, exist_ok=True)
    (root / 'home').mkdir(mode=0o700, exist_ok=True)
    (root / 'workspace/m3/brief.md').write_text('M3 acceptance fixture\n', encoding='utf-8')
    cfg.update(studio='m3', brief='m3/brief.md', real_enabled=False, claude=None,
               control_argv=[sys.executable, '-B', str(HERE / 'driver.py'), str(root / 'config.json')])
    if point in ('13', '14'):
        variable = 'ANPAI_M3_POINT' + point + '_CLOCK'
        clock = datetime.fromisoformat(os.getenv(variable, '2026-11-11T12:00:00+00:00'))
        if clock.tzinfo is None or clock.utcoffset() is None:
            raise ValueError('point ' + point + ' fixture clock needs a timezone')
        cfg['point' + point + '_clock'] = clock.isoformat()
    m1.dump(root / 'config.json', cfg)
    # No M3 fault is armed here. An unwired boundary refuses to start.
    m1.dump(root / 'test-config.json', {
        'fake': {'default': {'steps': [{'text': 'fake reply\n'}, {'result': 'success'}]},
                 'turn_timeout': 30, 'cancel_timeout': 3},
        'recovery_interval': 0.1})
    return cfg


class Driver(m1.Driver):
    def launch(self):
        home = self.root / 'home'
        home.mkdir(mode=0o700, exist_ok=True)
        saved = os.environ.copy()
        try:
            os.environ['HOME'] = str(home)
            os.environ['LC_ALL'] = 'C'
            allowed = {'PATH', 'TMPDIR', 'LANG', 'LC_ALL', 'HOME', 'PYTHONDONTWRITEBYTECODE',
                       'SYSTEMROOT', 'WINDIR', 'ANPAI_TEST_TMP_ROOT'}
            for key in list(os.environ):
                if key not in allowed:
                    os.environ.pop(key, None)
            popen = subprocess.Popen
            def launch_process(argv, **kwargs):
                if 'core.api' in argv:
                    settings = json.loads((self.root / 'config.json').read_text())
                    if 'stream_max_events' in settings:
                        kwargs['env']['ANPAI_STREAM_MAX_EVENTS'] = str(settings['stream_max_events'])
                    clock = settings.get('point' + settings.get('point', '') + '_clock')
                    if clock:
                        kwargs['env']['ANPAI_M3_FIXTURE_CLOCK'] = clock
                        argv = [*argv[:2], str(HERE / 'clocked_service.py'), *argv[2:]]
                return popen(argv, **kwargs)
            # M1 strips ambient ANPAI_* variables. Supply only these explicit
            # fixture settings at the service startup boundary.
            with patch.object(subprocess, 'Popen', side_effect=launch_process):
                return super().launch()
        finally:
            os.environ.clear()
            os.environ.update(saved)

    def reap_plugins(self):
        proc = subprocess.run(['ps', '-axww', '-o', 'pid=,command='], capture_output=True, text=True,
                              env={**os.environ, 'LC_ALL': 'C'})
        root = str(self.root)
        for line in proc.stdout.splitlines():
            fields = line.strip().split(None, 1)
            if len(fields) != 2:
                continue
            try:
                argv = shlex.split(fields[1])
            except ValueError:
                continue
            expected = str(m1.ROOT / PLUGIN_MARK)
            if (len(argv) < 6 or not Path(argv[0]).name.startswith('python')
                    or argv[1:4] != ['-I', '-B', expected] or argv[4] != '--home'
                    or not Path(argv[5]).is_relative_to(self.root)):
                continue
            pid = int(fields[0])
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def stop(self, crash=False):
        try:
            return super().stop(crash)
        finally:
            self.reap_plugins()

    def control(self, operation, **values):
        if operation == 'm3':
            sys.path.insert(0, str(m1.ROOT))
            from core.testing.control import call
            response = call(self.root / 'data/run/test/control.sock', {'op': 'm3', **values})
            if not response.get('ok'):
                raise RuntimeError(response.get('error', 'unknown'))
            return response
        result = super().control(operation, **values)
        if operation == 'cleanup':
            self.reap_plugins()
        return result


def main():
    import argparse
    import fcntl
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('config', type=Path)
    args = parser.parse_args()
    driver = Driver(json.loads(args.config.read_text(encoding='utf-8')))
    with (driver.root / 'driver.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        request = json.load(sys.stdin)
        print(json.dumps(driver.control(**request), ensure_ascii=False))


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print(json.dumps({'error': str(exc)}, ensure_ascii=False))
        raise SystemExit(1)
