"""Safety gates and isolated E1 service for the manually invoked UI test."""
from contextlib import ExitStack
import ctypes
import errno
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import plistlib
import re
import runpy
import select
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from xml.parsers.expat import ExpatError

from evidence import AX_FIELDS, IDENTIFIER_PATTERN, REDACTED, ROLES, SUBROLES
from fake_work import NOTES
from fixture import CREW, configuration, crew_bot, supervisor

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
HELPER = HERE / 'bin' / 'AnpaiAX'
SIGNING_IDENTITY = 'Anpai UI Test Signing (local)'
SIGNING_IDENTIFIER = 'app.anpai.ui.ax'
COOLDOWN = 600


def screen_lock_status():
    """Return the active console session's lock state, or None when unknown."""
    try:
        result = subprocess.run(['/usr/sbin/ioreg', '-n', 'Root', '-d1', '-a'],
                                check=True, capture_output=True, timeout=5)
        root = plistlib.loads(result.stdout)
        if isinstance(root, list) and len(root) == 1:
            root = root[0]
        if not isinstance(root, dict):
            return None
        users = root.get('IOConsoleUsers')
        if not isinstance(users, list) or any(not isinstance(user, dict) for user in users):
            return None
        if any('kCGSSessionOnConsoleKey' in user and
               type(user['kCGSSessionOnConsoleKey']) is not bool for user in users):
            return None
        console = [user for user in users if user.get('kCGSSessionOnConsoleKey') is True]
        if len(console) != 1:
            return None
        locked = console[0].get('CGSSessionScreenIsLocked', False)
        return locked if type(locked) is bool else None
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, OverflowError, ExpatError):
        return None


def private_dir(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise RuntimeError('测试状态目录不安全：' + str(path))


def compile_helper(output, *, checks=False):
    # Embed the same allowlist used by evidence.py without a runtime file dependency.
    schema = ('let identifierPattern = #' + json.dumps(IDENTIFIER_PATTERN) + '#\n'
              + 'let axRoles = Set(' + json.dumps(sorted(ROLES)) + ')\n'
              + 'let axSubroles = Set(' + json.dumps(sorted(SUBROLES)) + ')\n'
              + 'let redactedID = "' + REDACTED + '"\n')
    source = schema + (HERE / 'AXDriver.swift').read_text(encoding='utf-8')
    flags = ['-D', 'AX_DRIVER_CHECKS'] if checks else ['-O']
    cache = output.parent / 'module-cache' if checks else '/private/tmp/anpai-ui-swift-cache'
    subprocess.run(['/usr/bin/swiftc', '-module-cache-path', str(cache),
                    *flags, '-', '-o', str(output)], input=source, encoding='utf-8', check=True, timeout=90)


def signing_identity_fingerprint():
    message = '找不到可用的本机 UI 测试签名身份，请先运行 tests/ui/make-signing-identity.sh。'
    try:
        result = subprocess.run(['/usr/bin/security', 'find-identity', '-v', '-p', 'codesigning'],
                                check=True, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError(message) from None
    pattern = re.compile(r'^\s*\d+\)\s+([0-9A-Fa-f]{40})\s+"' +
                         re.escape(SIGNING_IDENTITY) + r'"\s*$')
    matches = [match.group(1).upper() for line in result.stdout.splitlines()
               if (match := pattern.fullmatch(line))]
    if not matches:
        raise RuntimeError(message)
    if len(matches) != 1:
        raise RuntimeError('存在多个同名 UI 测试签名身份，请只保留一个。')
    return matches[0]


def prepare_helper():
    fingerprint = signing_identity_fingerprint()
    source = HERE / 'AXDriver.swift'
    digest = hashlib.sha256(source.read_bytes() + AX_FIELDS.read_bytes()).hexdigest()
    stamp_contents = f'{digest}\n{SIGNING_IDENTITY}\n{SIGNING_IDENTIFIER}\n{fingerprint}\n'
    HELPER.parent.mkdir(parents=True, exist_ok=True)
    stamp = HELPER.with_suffix('.sha256')
    if HELPER.is_file() and stamp.is_file() and stamp.read_text() == stamp_contents:
        return HELPER
    tmp = HELPER.with_name('.AnpaiAX-building')
    try:
        compile_helper(tmp)
        subprocess.run(['/usr/bin/codesign', '--force', '--sign', SIGNING_IDENTITY,
                        '--identifier', SIGNING_IDENTIFIER, str(tmp)], check=True)
        os.replace(tmp, HELPER)
        stamp.write_text(stamp_contents)
    finally:
        tmp.unlink(missing_ok=True)
    return HELPER


def _spawn_check(result, operation):
    if result:
        raise OSError(result, f'{operation}: {os.strerror(result)}')


def _spawn_ax(path):
    """Start AnpaiAX with its own macOS responsibility, or return None if unavailable."""
    if sys.platform != 'darwin':
        return None
    lib = ctypes.CDLL('/usr/lib/libSystem.B.dylib')
    disclaim = getattr(lib, 'responsibility_spawnattrs_setdisclaim', None)
    if disclaim is None:
        return None

    # Darwin's opaque spawn handles are pointers. The SPI takes the address
    # of the handle, just like posix_spawnattr_setflags does.
    disclaim.argtypes = (ctypes.POINTER(ctypes.c_void_p), ctypes.c_bool)
    attr, actions = ctypes.c_void_p(), ctypes.c_void_p()
    attr_ref, actions_ref = ctypes.byref(attr), ctypes.byref(actions)
    with ExitStack() as resources, ExitStack() as streams:
        _spawn_check(lib.posix_spawnattr_init(attr_ref), 'posix_spawnattr_init')
        resources.callback(lib.posix_spawnattr_destroy, attr_ref)
        result = disclaim(attr_ref, True)
        if result in (errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP):
            return None
        _spawn_check(result, 'responsibility_spawnattrs_setdisclaim')

        # Match Popen: close other descriptors and restore Python-ignored signals.
        flags = ctypes.c_short(0x4000 | 0x0004)  # Darwin CLOEXEC_DEFAULT | SETSIGDEF
        defaults = ctypes.c_uint32((1 << (signal.SIGPIPE - 1)) | (1 << (signal.SIGXFSZ - 1)))
        _spawn_check(lib.posix_spawnattr_setflags(attr_ref, flags), 'posix_spawnattr_setflags')
        _spawn_check(lib.posix_spawnattr_setsigdefault(attr_ref, ctypes.byref(defaults)),
                     'posix_spawnattr_setsigdefault')
        _spawn_check(lib.posix_spawn_file_actions_init(actions_ref), 'posix_spawn_file_actions_init')
        resources.callback(lib.posix_spawn_file_actions_destroy, actions_ref)
        try:
            stderr_inherited = os.get_inheritable(2)
        except OSError as exc:
            if exc.errno != errno.EBADF:
                raise
            stderr_inherited = False
        if stderr_inherited:
            _spawn_check(lib.posix_spawn_file_actions_addinherit_np(actions_ref, 2),
                         'posix_spawn_file_actions_addinherit_np')

        child_in, parent_in = os.pipe()
        resources.callback(os.close, child_in)
        stdin = streams.enter_context(os.fdopen(parent_in, 'w', buffering=1))
        parent_out, child_out = os.pipe()
        resources.callback(os.close, child_out)
        stdout = streams.enter_context(os.fdopen(parent_out, 'r', buffering=1))
        for fd, target in ((child_in, 0), (child_out, 1)):
            if fd == target:
                _spawn_check(lib.posix_spawn_file_actions_addinherit_np(actions_ref, fd),
                             'posix_spawn_file_actions_addinherit_np')
            else:
                _spawn_check(lib.posix_spawn_file_actions_adddup2(actions_ref, fd, target),
                             'posix_spawn_file_actions_adddup2')

        executable = os.fsencode(path)
        argv = (ctypes.c_char_p * 2)(executable, None)
        env = [key + b'=' + value for key, value in os.environb.items()]
        envp = (ctypes.c_char_p * (len(env) + 1))(*env, None)
        pid = ctypes.c_int()
        _spawn_check(lib.posix_spawn(ctypes.byref(pid), executable, actions_ref, attr_ref, argv, envp),
                     'posix_spawn')
        streams.pop_all()
        return pid.value, stdin, stdout


class AX:
    def __init__(self):
        self.sequence = 0
        spawned = _spawn_ax(HELPER)
        self.uses_own_identity = spawned is not None
        if self.uses_own_identity:
            self.pid, self.stdin, self.stdout = spawned
        else:
            self.process = subprocess.Popen([str(HELPER)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            text=True, bufsize=1)
            self.stdin, self.stdout = self.process.stdin, self.process.stdout

    def call(self, command, **args):
        now = time.monotonic()
        deadline = now + 8
        retry_until = now + 1
        while True:
            result = self._request(command, args, deadline)
            # The helper sends this only before performing an action.
            if result.get('error') != 'BINDING_UNAVAILABLE' or time.monotonic() + .1 >= retry_until:
                break
            time.sleep(.1)
        if command == 'trusted':
            if self.uses_own_identity:
                print('辅助功能授权按这个固定文件检查：' + str(HELPER))
                if not result.get('trusted'):
                    print('若已启用仍未通过，请确认授权列表里选的是这个路径。')
            else:
                print('辅助功能授权已回退，按启动它的终端或启动链上的负责程序检查。')
                if not result.get('trusted'):
                    print('若固定文件已启用仍未通过，请给启动它的终端或负责程序授权。')
        return result

    def _request(self, command, args, deadline):
        self.sequence += 1
        self.stdin.write(json.dumps({'command': command, 'request': self.sequence, **args}, ensure_ascii=False) + '\n')
        self.stdin.flush()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([self.stdout], [], [], remaining)[0]:
                raise RuntimeError('辅助功能工具无响应')
            line = self.stdout.readline()
            if not line:
                raise RuntimeError('辅助功能工具已退出')
            result = json.loads(line)
            if result.get('request') == self.sequence:
                return result

    def close(self):
        try:
            self.stdin.close()
        finally:
            try:
                if self.uses_own_identity:
                    deadline = time.monotonic() + 3
                    while not os.waitpid(self.pid, os.WNOHANG)[0]:
                        if time.monotonic() >= deadline:
                            os.kill(self.pid, signal.SIGKILL)
                            os.waitpid(self.pid, 0)
                            break
                        time.sleep(.02)
                else:
                    try:
                        self.process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        self.process.kill()
                        self.process.wait()
            finally:
                self.stdout.close()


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


class _ProcBSDInfo(ctypes.Structure):
    # Darwin's struct proc_bsdinfo (sys/proc_info.h).
    _fields_ = [('flags_status_xstatus', ctypes.c_uint32 * 3),
                ('pid', ctypes.c_uint32), ('ppid', ctypes.c_uint32),
                ('uids_gids_reserved', ctypes.c_uint32 * 7),
                ('comm', ctypes.c_char * 16), ('name', ctypes.c_char * 32),
                ('files_groups_tty_nice', ctypes.c_uint32 * 6),
                ('seconds', ctypes.c_uint64), ('microseconds', ctypes.c_uint64)]


def app_start_time(pid):
    info = _ProcBSDInfo()
    try:
        proc_pidinfo = ctypes.CDLL('/usr/lib/libproc.dylib').proc_pidinfo
    except OSError:
        return None
    proc_pidinfo.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int)
    size = ctypes.sizeof(info)
    if (proc_pidinfo(pid, 3, 0, ctypes.byref(info), size) == size  # PROC_PIDTBSDINFO
            and (info.pid, info.ppid) == (pid, os.getpid())
            and info.seconds > 0 and info.microseconds < 1_000_000):
        return info.seconds, info.microseconds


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
        self.config.write_text(json.dumps(configuration(self.root), ensure_ascii=False))
        self.config.chmod(0o600)
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0))
            self.port = s.getsockname()[1]
        self.log = (self.root / 'service.log').open('ab')

    def signing(self):
        path = self.app / 'Contents/Resources/service-launch.py'
        # Loading the file through an import loader writes bytecode into the sealed bundle.
        launcher = runpy.run_path(str(path))
        try:
            return launcher['signing_arguments'](self.app)
        except subprocess.CalledProcessError as exc:
            detail = exc.stderr
            if isinstance(detail, bytes):
                detail = detail.decode(errors='replace')
            if '--verify' in exc.cmd:
                # The launcher uses quiet verification, which omits affected resource paths.
                verbose = subprocess.run([*exc.cmd[:-1], '--verbose=4', exc.cmd[-1]],
                                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                         text=True, errors='replace')
                if verbose.returncode and verbose.stdout.strip():
                    detail = verbose.stdout
            detail = (detail or '').strip() or str(exc)
            raise RuntimeError('无法验证临时包签名：\n' + detail) from exc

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
        return self.control({'op': 'status'})

    def control(self, request):
        path = str(self.data / 'run/test/control.sock')
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(2)
            conn.connect(path)
            conn.sendall(json.dumps(request).encode() + b'\n')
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

    def seed_crew(self, lead):
        # Only inert test prerequisites. Task creation, dispatch and reviews are
        # triggered by conversation messages sent from the window.
        crew = {'lead': lead['id']}
        for key in CREW:
            (self.workspace / key).mkdir()
            status, bot = self.request('POST', '/v1/bots', crew_bot(key))
            if status != 201 or bot['executors'][0]['cli'] != 'fake':
                raise RuntimeError('无法创建 fake 工作夹具')
            crew[key] = bot
        for key in ('quota', 'read'):
            status, session = self.request('POST', '/v1/sessions',
                                           {'bot_id': crew[key]['id'], 'workdir': key})
            if status != 201:
                raise RuntimeError('无法创建 fake 执行会话')
            crew[key + '_session'] = session
        payload = {'lead': crew['lead'], 'change': crew['quota_session'], 'read': crew['read_session']}
        payload['notes'] = {}
        for verdict, text in NOTES.items():
            code, ref = self.request('POST', '/v1/content', {'text': text, 'media_type': 'text/plain'})
            if code != 201:
                raise RuntimeError('无法准备验收说明夹具')
            payload['notes'][verdict] = ref
        (self.root / 'crew.json').write_text(json.dumps(payload))
        rule = {'id': 'ui-fallback', 'op': 'prefer', 'target': crew['change']['id'],
                'quote': 'UI验收固定后备执行者'}
        (self.workspace / 'owner-rules.json').write_text(json.dumps({'rules': [rule]}, ensure_ascii=False))
        result = self.control({'op': 'fault', 'scenario': 'quota_exhausted', 'bot_id': crew['quota']['id']})
        if not result.get('ok') or crew['quota']['id'] not in self.test_status()['quota_exhausted']:
            raise RuntimeError('隔离额度故障未生效')
        return crew

    def app_env(self):
        env = clean_env()
        env.update(ANPAI_TEST_MODE='1', ANPAI_PACKAGE_TEST_MODE='1', ANPAI_DATA_DIR=str(self.data),
                   ANPAI_API_PORT=str(self.port), ANPAI_WORKSPACE=str(self.workspace), PYTHONDONTWRITEBYTECODE='1')
        return env
