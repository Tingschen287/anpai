#!/usr/bin/env python3
"""M1 test 01 adapter: launch actual app processes and inspect OS-owned resources."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time


def lsof(*args):
    result = subprocess.run(['/usr/sbin/lsof', '-nP', '-Fpn', *args], capture_output=True, text=True)
    return result.stdout.splitlines() if result.returncode in (0, 1) else []


def main():
    command = json.load(sys.stdin)['operation']
    root = Path(os.environ['ANPAI_PACKAGE_RUN_DIR'])
    port = os.environ['ANPAI_API_PORT']
    if command == 'launch_app':
        logpath = root / ('app-' + str(time.time_ns()) + '.log')
        with logpath.open('wb') as log:
            env = {k: os.environ[k] for k in ('HOME', 'PATH', 'ANPAI_DATA_DIR', 'ANPAI_API_PORT', 'ANPAI_PACKAGE_TEST_MODE')}
            proc = subprocess.Popen([str(Path(os.environ['ANPAI_PACKAGE_TEST_APP']) / 'Contents/MacOS/Anpai')],
                                    cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        with (root / 'app-pids').open('a') as f:
            f.write(str(proc.pid) + '\n')
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if 'Anpai service ready:' in logpath.read_text(errors='replace'):
                print('{}')
                return
            if proc.poll() is not None:
                raise RuntimeError('application exited before connecting')
            time.sleep(.1)
        raise RuntimeError('application did not connect')
    if command == 'inspect_service':
        db = str(Path(os.environ['ANPAI_DATA_DIR']) / 'ledger.sqlite3')
        writers = [int(line[1:]) for line in lsof(db) if line.startswith('p')]
        names = [line[1:] for line in lsof('-iTCP:' + port, '-sTCP:LISTEN') if line.startswith('n')]
        listeners = sorted({name.rsplit(':', 1)[0] for name in names})
        print(json.dumps({'writer_pids': writers, 'listeners': listeners}))
        return
    raise RuntimeError('unsupported test operation: ' + command)


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
