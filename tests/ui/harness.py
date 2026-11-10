"""Safety gates and isolated E1 service for the manually invoked UI test."""
import fcntl
import hashlib
import http.client
import importlib.util
import json
import os
from pathlib import Path
import select
import socket
import stat
import subprocess
import sys
import tempfile
import time
import uuid

from fixture import configuration, supervisor

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
HELPER = HERE / 'bin' / 'AnpaiAX'
COOLDOWN = 600


def private_dir(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise RuntimeError('测试状态目录不安全：' + str(path))


def prepare_helper():
    source = HERE / 'AXDriver.swift'
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    HELPER.parent.mkdir(parents=True, exist_ok=True)
    stamp = HELPER.with_suffix('.sha256')
    if HELPER.is_file() and stamp.is_file() and stamp.read_text().strip() == digest:
        return HELPER
    if HELPER.exists() or stamp.exists():
        raise RuntimeError('辅助工具源码已变。请删除 tests/ui/bin 后重新准备，并重新检查授权。')
    tmp = HELPER.with_name('.AnpaiAX-building')
    try:
        subprocess.run(['/usr/bin/swiftc', '-module-cache-path', '/private/tmp/anpai-ui-swift-cache',
                        '-O', str(source), '-o', str(tmp)], check=True)
        subprocess.run(['/usr/bin/codesign', '--force', '--sign', '-', str(tmp)], check=True)
        os.replace(tmp, HELPER)
        stamp.write_text(digest + '\n')
    finally:
        tmp.unlink(missing_ok=True)
    return HELPER


class AX:
    def __init__(self):
        self.process = subprocess.Popen([str(HELPER)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        text=True, bufsize=1)

    def call(self, command, **args):
        self.process.stdin.write(json.dumps({'command': command, **args}, ensure_ascii=False) + '\n')
        self.process.stdin.flush()
        if not select.select([self.process.stdout], [], [], 8)[0]:
            raise RuntimeError('辅助功能工具无响应')
        line = self.process.stdout.readline()
        if not line:
            raise RuntimeError('辅助功能工具已退出')
        return json.loads(line)

    def close(self):
        self.process.stdin.close()
        try:
            self.process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()


class Gate:
    """Exclusive per-user lock plus durable checkout and machine-local timestamps.

    An incomplete run fails closed. The lock is held throughout the entire app lifetime.
    """
    def __init__(self, local, shared):
        self.local, self.shared = Path(local), Path(shared)
        self.lock = None

    def __enter__(self):
        private_dir(self.local)
        private_dir(self.shared)
        path = self.shared / 'lock'
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            os.close(fd)
            raise RuntimeError('测试锁不安全')
        self.lock = os.fdopen(fd, 'r+')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.lock.close()
            self.lock = None
            raise RuntimeError('已有一轮界面测试正在运行') from None
        return self

    def __exit__(self, *_):
        if self.lock:
            self.lock.close()

    def records(self):
        for directory in (self.local, self.shared):
            path = directory / 'last-run.json'
            if not path.exists() and not path.is_symlink():
                continue
            try:
                if path.is_symlink():
                    raise ValueError('symlink')
                data = json.loads(path.read_text())
                if (data.get('phase') not in ('active', 'complete') or
                        not isinstance(data.get('time'), (int, float)) or isinstance(data['time'], bool) or
                        not 0 < data['time'] < float('inf')):
                    raise ValueError('bad record')
            except (OSError, ValueError, TypeError):
                raise RuntimeError('冷却记录损坏，拒绝启动') from None
            yield data

    def check(self, now=None):
        now = time.time() if now is None else now
        for record in self.records():
            if record['phase'] == 'active':
                raise RuntimeError('上一轮未确认正常退出；请按 README 恢复冷却记录')
            elapsed = now - record['time']
            if elapsed < COOLDOWN:
                raise RuntimeError(f'距离上一轮结束不足 10 分钟；还需等待 {max(1, int(COOLDOWN - elapsed + 1))} 秒')

    def record(self, phase, now=None):
        payload = json.dumps({'phase': phase, 'time': time.time() if now is None else now})
        for directory in (self.local, self.shared):
            fd, name = tempfile.mkstemp(prefix='.last-run-', dir=directory)
            try:
                with os.fdopen(fd, 'w') as out:
                    out.write(payload)
                    out.flush()
                    os.fsync(out.fileno())
                os.replace(name, directory / 'last-run.json')
            finally:
                if os.path.exists(name):
                    os.unlink(name)


def clean_env():
    return {k: v for k, v in os.environ.items() if not k.startswith('ANPAI_') and
            k not in ('PYTHONPATH', 'PYTHONHOME', 'VIRTUAL_ENV', '__PYVENV_LAUNCHER__')}


class Service:
    def __init__(self, root, app):
        self.root, self.app, self.process = Path(root), Path(app), None
        self.data = self.root / 'data'
        self.workspace = self.root / 'workspace'
        (self.workspace / 'ui').mkdir(parents=True)
        (self.workspace / 'ui/brief.md').write_text('UI fixture\n')
        self.config = self.root / 'test-config.json'
        self.config.write_text(json.dumps(configuration(), ensure_ascii=False))
        self.config.chmod(0o600)
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0))
            self.port = s.getsockname()[1]
        self.log = (self.root / 'service.log').open('ab')

    def signing(self):
        path = self.app / 'Contents/Resources/service-launch.py'
        spec = importlib.util.spec_from_file_location('ui_service_launcher', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.signing_arguments(self.app)

    def start(self):
        if self.process and self.process.poll() is None:
            raise RuntimeError('隔离服务已运行')
        env = clean_env()
        env.update(ANPAI_TEST_MODE='1', PYTHONDONTWRITEBYTECODE='1')
        args = [sys.executable, '-B', '-m', 'core.api', '--data-dir', str(self.data), '--port', str(self.port),
                '--workspace', str(self.workspace), '--test-config', str(self.config),
                '--claude-command', '/nonexistent/anpai-ui-model-disabled', *self.signing()]
        self.process = subprocess.Popen(args, cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                                        stdout=self.log, stderr=self.log)
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise RuntimeError('隔离服务启动失败')
            try:
                status, _ = self.request('GET', '/v1/snapshot')
                if status == 200 and self.test_status().get('test_mode') is True:
                    return
            except (OSError, ValueError):
                pass
            time.sleep(.1)
        raise RuntimeError('隔离服务未就绪')

    def stop(self):
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.process.kill()  # only our isolated service, never the App
                self.process.wait(timeout=5)
        self.process = None

    def close(self):
        self.stop()
        self.log.close()

    def test_status(self):
        path = str(self.data / 'run/test/control.sock')
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(2)
            conn.connect(path)
            conn.sendall(b'{"op":"status"}\n')
            with conn.makefile('rb') as stream:
                return json.loads(stream.readline())

    def request(self, method, path, body=None, extra_headers=None):
        token = (self.data / 'run/token').read_text().strip()
        headers = {'Authorization': 'Bearer ' + token}
        if body is not None:
            headers.update({'Content-Type': 'application/json', 'Idempotency-Key': uuid.uuid4().hex})
        headers.update(extra_headers or {})
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            conn.request(method, path, None if body is None else json.dumps(body, ensure_ascii=False).encode(), headers)
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def get(self, path):
        status, value = self.request('GET', path)
        if status != 200:
            raise RuntimeError(f'隔离服务返回 HTTP {status}')
        return value

    def seed(self):
        status, bot = self.request('POST', '/v1/bots', supervisor())
        if status != 201 or bot['executors'][0]['cli'] != 'fake':
            raise RuntimeError('fake 主管夹具创建失败')
        return bot

    def app_env(self):
        env = clean_env()
        env.update(ANPAI_TEST_MODE='1', ANPAI_PACKAGE_TEST_MODE='1', ANPAI_DATA_DIR=str(self.data),
                   ANPAI_API_PORT=str(self.port), PYTHONDONTWRITEBYTECODE='1')
        return env
