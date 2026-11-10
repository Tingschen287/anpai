"""Headless acceptance fixture. No App executable, bridge proof or database writes."""
import argparse
import fcntl
import http.client
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[3]
HERE = Path(__file__).resolve().parent
REAL_POINTS = {'03', '04', '05', '08', '09', '10'}


def dump(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')
    path.chmod(0o600)


def configure(root, point, calls):
    """Create private configuration, never a user's live account/data directory."""
    root = Path(root).resolve()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    root.chmod(0o700)
    (root / 'workspace/m1').mkdir(parents=True)
    (root / 'workspace/m1/brief.md').write_text('M1 acceptance fixture\n')
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        port = probe.getsockname()[1]
    cfg = {'isolated': True, 'headless': True, 'fixture_root': str(root), 'point': point,
           'base_url': f'http://127.0.0.1:{port}', 'token_file': str(root / 'data/run/token'),
           'db': str(root / 'data/ledger.sqlite3'), 'timeout': 90, 'studio': 'm1', 'brief': 'm1/brief.md',
           'test_executor': {'cli': 'fake', 'model': 'fixture', 'effort': 'low'},
           'executor': {'cli': 'claude-code', 'model': 'sonnet', 'effort': 'low'},
           'real_enabled': os.getenv('ANPAI_M1_REAL_CLAUDE') == '1' and point in REAL_POINTS,
           'calls': str(Path(calls).resolve()), 'claude': shutil.which('claude'),
           'control_argv': [sys.executable, '-B', str(HERE / 'driver.py'), str(root / 'config.json')],
           'status_argv': [sys.executable, '-B', '-m', 'core.cli', 'status'],
           'ask_argv': [sys.executable, '-B', '-m', 'core.cli', 'ask'],
           'cli_env': {'ANPAI_TOKEN_FILE': str(root / 'data/run/token')}}
    # core.api has no server test-config/fake-connector flag. Do not invent one or
    # replace claude-code with a fake. GET /v1/status exposes the missing registration.
    dump(root / 'config.json', cfg)
    return cfg


def ps(pid):
    p = subprocess.run(['ps', '-p', str(pid), '-o', 'ppid=,pgid=,stat=,lstart=,command='],
                       capture_output=True, text=True, check=False)
    fields = p.stdout.strip().split(None, 8)
    if p.returncode or len(fields) < 9 or fields[2].startswith('Z'):
        return None
    return {'ppid': int(fields[0]), 'pgid': int(fields[1]),
            'birth': ' '.join(fields[3:8]), 'command': fields[8]}


class Driver:
    def __init__(self, cfg):
        self.cfg = cfg
        self.root = Path(cfg['fixture_root']).resolve()
        if cfg.get('isolated') is not True or cfg.get('headless') is not True:
            raise RuntimeError('驱动缺陷: 只允许隔离的无界面配置')
        if Path(cfg['db']).resolve() != self.root / 'data/ledger.sqlite3':
            raise RuntimeError('驱动缺陷: 数据目录不在本夹具内')
        self.state = self.root / 'service.json'
        self.processes = []

    def request(self, method, path, body=None):
        u = urlsplit(self.cfg['base_url'])
        conn = http.client.HTTPConnection(u.hostname, u.port, timeout=3)
        token = Path(self.cfg['token_file']).read_text().strip()
        headers = {'Authorization': 'Bearer ' + token}
        if body is not None:
            import uuid
            headers.update({'Idempotency-Key': uuid.uuid4().hex, 'Content-Type': 'application/json'})
        try:
            conn.request(method, path, None if body is None else json.dumps(body), headers)
            response = conn.getresponse()
            value = json.loads(response.read())
            if response.status >= 400:
                raise RuntimeError(f'产品缺陷: {method} {path} HTTP {response.status}')
            return value
        finally:
            conn.close()

    def owned(self):
        if not self.state.exists():
            return None
        state = json.loads(self.state.read_text())
        info = ps(state['pid'])
        if info and (info['birth'] != state['birth'] or '-m core.api' not in info['command']
                     or str(self.root / 'data') not in info['command']):
            raise RuntimeError('驱动缺陷: PID 已复用或不属于隔离服务，拒绝操作')
        return state if info else None

    def launch(self):
        if self.owned():
            self.request('GET', '/v1/status')
            return {}
        cfg = self.cfg
        u = urlsplit(cfg['base_url'])
        argv = [sys.executable, '-B', '-m', 'core.api', '--data-dir', str(self.root / 'data'),
                '--runtime-dir', str(self.root / 'data/run'), '--workspace', str(self.root / 'workspace'),
                '--port', str(u.port), '--claude-command',
                shlex.join([sys.executable, '-B', str(HERE / 'claude_guard.py'), str(self.root / 'config.json')])]
        # Ambient ANPAI_* signer/workspace/config values must not cross into this fixture.
        env = {k: v for k, v in os.environ.items() if not k.startswith('ANPAI_')}
        env['PYTHONDONTWRITEBYTECODE'] = '1'
        with (self.root / 'service.log').open('ab') as log:
            proc = subprocess.Popen(argv, cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                                    stdout=log, stderr=log, start_new_session=True)
        self.processes.append(proc)  # retain Popen until stop() can reap it in in-process checks
        info = ps(proc.pid)
        if not info:
            raise RuntimeError('环境: 无界面服务未启动')
        dump(self.state, {'pid': proc.pid, 'birth': info['birth']})
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f'环境: 服务启动退出 {proc.returncode}；查看私有 service.log')
            try:
                # Snapshot is ledger-backed: this also waits until backend wiring is complete.
                self.request('GET', '/v1/snapshot')
                return {}
            except (OSError, ValueError, RuntimeError):
                time.sleep(.05)
        self.stop()
        raise RuntimeError('环境: 无界面服务启动超时')

    def stop(self, crash=False):
        state = self.owned()
        if state:
            os.kill(state['pid'], signal.SIGKILL if crash else signal.SIGTERM)
            deadline = time.monotonic() + 12
            def same_process():
                info = ps(state['pid'])
                return info is not None and info['birth'] == state['birth']
            # macOS can replace command text while a process exits. Identity was
            # checked before signalling; now wait by birth, without signalling again.
            while same_process() and time.monotonic() < deadline:
                time.sleep(.05)
            if same_process():
                raise RuntimeError('产品缺陷: 服务没有正常退出')
        for proc in self.processes:
            if proc.poll() is not None:
                proc.wait()
        return {}

    def records(self):
        path = Path(self.cfg['calls'])
        if not path.exists():
            return []
        with path.open() as stream:
            fcntl.flock(stream, fcntl.LOCK_SH)
            return [json.loads(line) for line in stream if line.strip()]

    def connectors(self, sid=None):
        native = None
        if sid:
            native = next(s['cli_session_id'] for s in self.request('GET', '/v1/sessions')['items'] if s['id'] == sid)
        return [r for r in self.records() if r['event'] == 'start'
                and r.get('fixture') == str(self.root) and (not sid or r['session_id'] == native)]

    def kill_connector(self, record):
        info = ps(record['pid'])
        if not info:
            return False
        # The guard is the CLI process group's leader; children share that group.
        if (info['birth'] != record['birth'] or info['pgid'] != record['pid']
                or str(HERE / 'claude_guard.py') not in info['command']
                or str(self.root / 'config.json') not in info['command']):
            raise RuntimeError('驱动缺陷: 连接器身份不匹配，拒绝杀进程')
        os.killpg(record['pid'], signal.SIGKILL)
        return True

    def sql(self, query):
        p = subprocess.run(['sqlite3', '-readonly', '-json', self.cfg['db'], query],
                           capture_output=True, text=True, check=True)
        return json.loads(p.stdout or '[]')

    def control(self, operation, **values):
        if operation in ('launch_app', 'launch_service'):
            return self.launch()  # legacy fixture verb; never launches an App
        if operation in ('quit_app', 'quit_service', 'crash_service'):
            return self.stop(crash=operation == 'crash_service')
        if operation == 'restart_service':
            self.stop()
            return self.launch()
        if operation == 'cleanup':
            for record in self.connectors():
                self.kill_connector(record)
            return self.stop()
        if operation == 'inspect_service':
            if not self.owned():
                raise RuntimeError('环境: 无运行中的隔离服务')
            lsof = shutil.which('lsof') or '/usr/sbin/lsof'
            def inspect(*args):
                p = subprocess.run([lsof, '-nP', '-Fpan', *args], capture_output=True, text=True)
                if p.returncode not in (0, 1):
                    raise RuntimeError('环境: lsof 观测失败')
                return p.stdout.splitlines()
            pid, writers = None, set()
            for line in inspect(self.cfg['db']):
                if line.startswith('p'):
                    pid = int(line[1:])
                if line in ('aw', 'au'):
                    writers.add(pid)
            names = [s[1:] for s in inspect('-a', '-p', str(self.owned()['pid']), '-iTCP', '-sTCP:LISTEN') if s.startswith('n')]
            return {'writer_pids': sorted(writers), 'listeners': sorted({s.rsplit(':', 1)[0] for s in names})}
        if operation == 'crash_connector':
            state = next(s['state'] for s in self.request('GET', '/v1/sessions')['items'] if s['id'] == values['session_id'])
            if state != 'busy':
                raise RuntimeError('环境: 模型已经完成输出，当前不是 busy，无法在工作中制造崩溃')
            records = self.connectors(values['session_id'])
            if not any(self.kill_connector(r) for r in reversed(records)):
                raise RuntimeError('环境: 连接器已经退出，不能制造进程崩溃')
            return {}
        if operation == 'observe':
            records = self.connectors(values['session_id'])
            sid = values['session_id']
            if not sid.isalnum():
                raise RuntimeError('驱动缺陷: 非法 session_id')
            events = self.sql("SELECT e.payload FROM turn_events e JOIN session_turns t ON t.id=e.turn_id "
                              "WHERE t.session_id='" + sid + "' AND e.kind='tool_call';")
            calls = []
            for event in events:
                payload = json.loads(event['payload'])
                command = payload.get('input', {}).get('command')
                if command:
                    calls.append(command)
            return {'connector_starts': len(records), 'deliveries': len(records), 'tool_calls': calls}
        if operation == 'session_identity':
            records = self.connectors(values['session_id'])
            if records:
                path = self.root / ('identity-' + records[-1]['session_id'] + '.json')
                if path.is_file():
                    return json.loads(path.read_text())
            raise RuntimeError('产品缺陷: 未启动连接器子进程，缺少导出已签发 ANPAI_SESSION 的测试适配器')
        if operation == 'fault' and values.get('scenario') == 'clear':
            return {}  # no fault was installed: unsupported scenarios fail before mutation
        if operation in ('proof', 'resume_proof', 'inspect_renderer', 'inspect_failure'):
            raise RuntimeError('环境: 需要签名 App/窗口实测，见 OWNER-TRIAL.md；后台禁止打开窗口')
        if operation == 'wait_recovery_cycle':
            raise RuntimeError('产品缺陷: 没有可观测的周期恢复时钟；当前仅启动时恢复，不能用 sleep 冒充两个周期')
        raise RuntimeError('产品缺陷: 服务缺少测试配置/适配器: ' + operation + '/' + str(values.get('scenario', '')))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('config', type=Path)
    args = parser.parse_args()
    driver = Driver(json.loads(args.config.read_text()))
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
