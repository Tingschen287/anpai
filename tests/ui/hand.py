#!/usr/bin/env python3
"""Manual UX trial: seed a spoilable fixture, start one window, never drive it.

`run.py --milestone` drives its own steps and quits, so it cannot be used to try the product by
hand. This launcher reuses the milestone safety gates (no CI, one App at a time, unlocked screen,
the same exclusive lock and the same 10-minute cooldown record), builds the same temporary signed
bundle and isolated E1 service, and seeds synthetic data that exposes layout and motion defects.
It starts the App once, blocks until the window quits, then stops the service, records the
cooldown and removes the fixture. `--stop` asks a running trial to quit normally from another
terminal and only reports "已退出" once this round's App is confirmed gone; `--stop --force`
signals only the PID this launcher recorded, SIGTERM first and SIGKILL five seconds later. Every fixture string here is synthetic; no real name, message or data is written.
"""
import argparse
import ctypes
import errno
import json
import os
from pathlib import Path
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid

from fixture import supervisor
from harness import Gate, HERE, ROOT, Service, private_dir, screen_lock_status

APP_SUFFIX = '/Anpai.app/Contents/MacOS/Anpai'
DEFAULT_SERVICE_MARKER = '/Library/Application Support/Anpai'
SHARED = Path('/private/tmp') / f'anpai-ui-automation-{os.getuid()}'
STATE_NAME = 'hand.json'
SUPERVISOR_CAPABILITIES = ['conversation', 'decision', 'task', 'dispatch', 'ledger_read_once']
LONG_ROUNDS = 29
INTERRUPTED_ROUND = 13
TOOL_ROUNDS = frozenset({3, 7, 11, 17, 23, 27})
STREAM_PROMPT = '实时流示例：把第二批要点逐行写出来'
STREAM_LINES = 200
STREAM_INTERVAL = .55

REPLIES = [
    '''## 第 {n} 轮：先把边界划清

结论：这一轮不改协议，只改展示。

- 列表项要能看出「谁在等谁」🙂
- 长链接不要撑破气泡
- 中英混排 mixed with English 也要对齐

优先级：先修溢出，再谈排版。
''',
    '''分三步走：

1. 先把输入收窄成白名单
2. 再把结果落盘
3. 最后补一条回归用例

```python
def normalize(text: str) -> str:
    return " ".join(text.split())
```

参考链接：https://example.com/docs/anpai/ux/reference/a-very-long-path-that-should-wrap-instead-of-overflowing-the-bubble?with=query&and=more&more=still
''',
    '''| 场景 | 现状 | 期望 |
|---|---|---|
| 长链接 | 溢出气泡 | 自动换行 |
| 表格 | 纯文本 | 对齐显示 |
| 代码块 | 无等宽 | 等宽字体 |

结论：表格现在只是纯文本，看起来像乱码。
''',
    '''先说现象。

> 引用一段：输出很长时，窗口会自动滚到底部，往回翻一下就被拽回来。

行内代码 `materialize()` 现在和普通文字一样，没有等宽。

再补一段：emoji 🙂👍🚧、中文标点「」，English mixed with 中文，还有数字 1,234.56。
''',
    '''## 观察

- 打字时输入框高度会跳
- 发送后气泡先空白一小会儿
- 工具步骤默认展开，占满屏幕
  1. 子项一
  2. 子项二

（这条是合成夹具，不是真实结论。）
''',
    '''Here is a short English block to check mixed-language line height.

The bubble should keep a readable line height across 中文 and English, and this link should not
force a horizontal scrollbar: https://example.com/very/long/path/that/keeps/going/and/going/until/it/wraps

Done.
''',
    '''这一轮写长一点，看看自动滚动和长段落：''' + '重复的合成文字，' * 60 + '''

（上面这段是重复的合成文字，用来把气泡拉长。）
''',
    '''### 第三级标题

- [ ] 未完成项
- [x] 已完成项
- 普通项

正文和列表之间应该有间距。现在看起来挤在一起。
''',
]

DECISIONS = [
    ('长链接换行和表格对齐，先做哪个？', ['长链接换行', '表格对齐'], 0),
    ('周末的构建窗口要不要延到 20:00？', ['延到 20:00', '保持原样'], 1),
    ('示例会话在本地保留多久？', ['保留 7 天', '只保留 1 天'], 1),
]

EVENTS = [
    ('示例来源', '合成发送者甲', '合成事件一：周报模板第三版已上传，请看是否需要合并。',
     {'category': 'notice', 'urgency': 'normal', 'summary': '合成事件：周报模板第三版'}),
    ('示例来源', '合成发送者乙', '合成事件二：明天 10:00 的评审改到 14:00。',
     {'category': 'schedule', 'urgency': 'high', 'summary': '合成事件：评审改到下午'}),
    ('示例群', '合成发送者丙', '合成事件三：这条没有处理，看看界面会怎么显示。', None),
]

HANDED_BACK_TITLE = '核对交回产物与回归清单'
TASKS = [
    ('整理长会话里的展示问题', True, 'running'),
    ('复核事件页的空状态', False, 'waiting'),
    (HANDED_BACK_TITLE, False, 'handed_back'),
]

LOCKED_MESSAGE = '屏幕已锁定，界面验收不开跑；解锁后重试'
UNKNOWN_LOCK_MESSAGE = '无法判断屏幕锁定状态，界面验收不开跑；请检查 ioreg 后重试'

# `--stop` only reports "已退出" once this round's App is confirmed gone; a blocked window must
# never leave the launcher holding the exclusive queue without saying so.
STOP_WAIT = 30
FORCE_GRACE = 5
POLL_INTERVAL = .5
BLOCKED_MESSAGE = ('App 没有退出：可能有弹窗或未保存提示挡着。请关掉弹窗后重试，'
                   '或确认后运行 `hand.py --stop --force`')
# A PID is only ever signalled after the kernel still shows the very process this round started.
IDENTITY_MESSAGE = '身份变了，未发信号'
PROC_PIDTBSDINFO = 3
MAXCOMLEN = 16  # sys/param.h


class ProcBSDInfo(ctypes.Structure):
    # struct proc_bsdinfo from the macOS SDK's sys/proc_info.h.
    _fields_ = [
        ('pbi_flags', ctypes.c_uint32),
        ('pbi_status', ctypes.c_uint32),
        ('pbi_xstatus', ctypes.c_uint32),
        ('pbi_pid', ctypes.c_uint32),
        ('pbi_ppid', ctypes.c_uint32),
        ('pbi_uid', ctypes.c_uint32),
        ('pbi_gid', ctypes.c_uint32),
        ('pbi_ruid', ctypes.c_uint32),
        ('pbi_rgid', ctypes.c_uint32),
        ('pbi_svuid', ctypes.c_uint32),
        ('pbi_svgid', ctypes.c_uint32),
        ('rfu_1', ctypes.c_uint32),
        ('pbi_comm', ctypes.c_char * MAXCOMLEN),
        ('pbi_name', ctypes.c_char * (2 * MAXCOMLEN)),
        ('pbi_nfiles', ctypes.c_uint32),
        ('pbi_pgid', ctypes.c_uint32),
        ('pbi_pjobc', ctypes.c_uint32),
        ('e_tdev', ctypes.c_uint32),
        ('e_tpgid', ctypes.c_uint32),
        ('pbi_nice', ctypes.c_int32),
        ('pbi_start_tvsec', ctypes.c_uint64),
        ('pbi_start_tvusec', ctypes.c_uint64),
    ]


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def unique():
    return uuid.uuid4().hex


def require_macos():
    require(sys.platform == 'darwin', '只在 macOS 上运行')


def require_unlocked(announce=False):
    status = screen_lock_status()
    if announce:
        print('屏幕未锁定' if status is False else LOCKED_MESSAGE if status is True else UNKNOWN_LOCK_MESSAGE)
    if status is True:
        raise RuntimeError(LOCKED_MESSAGE)
    if status is not False:
        raise RuntimeError(UNKNOWN_LOCK_MESSAGE)


def require_liang():
    if not os.environ.get('ANPAI_LIANG_PATH'):
        raise RuntimeError('请设置固定提交量仓的 ANPAI_LIANG_PATH')


_libproc = None


def process_executable(pid):
    """Full executable path of a live PID, or None when that PID no longer exists.

    Uses the kernel, not the process name. A query the kernel cannot answer raises: an unknown
    state must never read as "gone", or a window could be left running after a cleanup.
    """
    global _libproc
    if _libproc is None:
        try:
            lib = ctypes.CDLL('/usr/lib/libproc.dylib', use_errno=True)
        except OSError as exc:
            raise RuntimeError('无法读取进程状态：' + str(exc)) from exc
        lib.proc_pidpath.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32)
        lib.proc_pidpath.restype = ctypes.c_int
        lib.proc_pidinfo.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p,
                                    ctypes.c_int)
        lib.proc_pidinfo.restype = ctypes.c_int
        _libproc = lib
    buffer = ctypes.create_string_buffer(4096)
    if _libproc.proc_pidpath(int(pid), buffer, ctypes.sizeof(buffer)) <= 0:
        if ctypes.get_errno() == errno.ESRCH:
            return None
        raise RuntimeError(f'无法确认进程状态（PID {pid}）')
    return buffer.value.decode('utf-8', 'replace')


def process_start_time(pid):
    """(seconds, microseconds) the kernel recorded as this PID's start, or None when it is gone.

    Read the SDK structure only when the kernel returns its exact size. A different size or a
    value that cannot be a start time raises instead of making an unknown layout look valid.
    """
    global _libproc
    if _libproc is None:
        process_executable(pid)
    buffer = ctypes.create_string_buffer(256)
    written = _libproc.proc_pidinfo(int(pid), PROC_PIDTBSDINFO, 0, buffer, ctypes.sizeof(buffer))
    if written <= 0:
        if ctypes.get_errno() == errno.ESRCH:
            return None
        raise RuntimeError(f'无法确认进程启动时间（PID {pid}）')
    expected = ctypes.sizeof(ProcBSDInfo)
    if written != expected:
        raise RuntimeError(f'无法确认进程启动时间（PID {pid}）：结构大小不符（{written} / {expected} 字节）')
    info = ProcBSDInfo.from_buffer_copy(buffer)
    seconds = info.pbi_start_tvsec
    microseconds = info.pbi_start_tvusec
    if not (0 < microseconds < 1_000_000 and 0 < seconds <= time.time() + 60):
        raise RuntimeError(f'无法确认进程启动时间（PID {pid}）：读到的值不像启动时间')
    return seconds, microseconds


def same_process(pid, executable, start):
    """True only when this PID still names the very process this round recorded.

    All three must agree: the PID, the kernel's executable path and the kernel's start time. A
    reused PID keeps the number but never the start time, so it can never read as the original.
    """
    current = process_executable(pid)
    if current is None:
        return False
    current_start = process_start_time(pid)
    if current_start is None:
        return False
    return current == executable and current_start == tuple(start)


def open_watch_queue():
    """A kqueue for watching one process, or None when this platform cannot give one."""
    try:
        return select.kqueue()
    except (AttributeError, OSError):
        return None


class ProcessWatch:
    """One process this round started, watched so that a reused PID is never signalled.

    A kqueue NOTE_EXIT knote is bound to the process object rather than to the number: once the
    original exits, the knote fires even if the PID has already been handed to another process.
    Every signal is preceded by a fresh identity check (knote, executable path, start time); when
    that check cannot be answered the caller gets an error and nothing is sent.
    """

    def __init__(self, pid, executable, start):
        self.pid, self.executable, self.start = pid, executable, tuple(start)
        self.gone = False
        self.confirmed = False
        self.unavailable = None
        self.queue = open_watch_queue()
        if self.queue is None:
            self.unavailable = 'kqueue 不可用'
            return
        try:
            self.queue.control([select.kevent(pid, select.KQ_FILTER_PROC,
                                              select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                                              select.KQ_NOTE_EXIT)], 0)
        except (OSError, AttributeError, ValueError) as exc:
            self.close()
            if isinstance(exc, OSError) and exc.errno == errno.ESRCH:
                self.gone = True
            else:
                self.unavailable = str(exc)

    def close(self):
        if self.queue is not None:
            try:
                self.queue.close()
            except OSError:
                pass
            self.queue = None

    def exited(self):
        """True once the kernel reports that the watched process itself is gone."""
        if self.gone:
            return True
        if self.queue is None:
            return False
        try:
            events = self.queue.control(None, 8, 0)
        except OSError as exc:
            raise RuntimeError('无法确认进程是否已退出：' + str(exc)) from exc
        if any(event.ident == self.pid and event.filter == select.KQ_FILTER_PROC for event in events):
            self.gone = True
        return self.gone

    def is_original(self):
        """True only when this PID still names the recorded process right now; raises when unknown."""
        if self.exited():
            return False
        if self.queue is None:
            raise RuntimeError('无法监听进程退出：' + (self.unavailable or 'kqueue 不可用'))
        if not same_process(self.pid, self.executable, self.start):
            return False
        self.confirmed = True
        return True

    def gone_now(self):
        """True when the recorded process is confirmed gone, False while it still runs.

        Once the watch has been confirmed on the original, the knote alone decides; until then the
        full identity check runs, so a watch bound to a reused PID can never read as "still ours".
        """
        if self.exited():
            return True
        if self.confirmed and self.queue is not None:
            return False
        return not same_process(self.pid, self.executable, self.start)

    def signal(self, signum):
        """Signal only the process this round started. False when that is no longer certain."""
        if not self.is_original() or self.exited():
            return False
        signal_process(self.pid, signum)
        return True


def anpai_processes(timeout=10):
    """PID -> executable path for every running Anpai window, from LaunchServices and ps.

    Both sources must answer. An unreadable or unparsable process table raises instead of
    returning an empty set: "cannot tell" must never pass for "nothing is running".
    """
    found = {}
    # A caller that is waiting on a deadline passes its remaining time, so one slow query can
    # never push a 30 second wait past 30 seconds.
    deadline = time.monotonic() + timeout

    def budget():
        return max(.1, deadline - time.monotonic())

    try:
        listed = subprocess.run(['/usr/bin/lsappinfo', 'list'], capture_output=True, text=True,
                                timeout=budget())
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError('无法查询已运行的 App：' + str(exc)) from exc
    if listed.returncode != 0:
        raise RuntimeError('无法查询已运行的 App：lsappinfo 退出码 ' + str(listed.returncode))
    for block in listed.stdout.split('\n\n'):
        if 'bundleID="app.anpai.mac"' not in block:
            continue
        exe = re.search(r'executable path="([^"]+)"', block)
        pid = re.search(r'(?m)^\s*pid = (\d+)', block)
        if not (exe and pid):
            raise RuntimeError('无法解析已运行的 Anpai App 条目')
        found[int(pid.group(1))] = exe.group(1)
    try:
        table = subprocess.run(['/bin/ps', '-axo', 'pid=,comm='], capture_output=True, text=True,
                               timeout=budget())
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError('无法查询已运行的 App：' + str(exc)) from exc
    if table.returncode != 0:
        raise RuntimeError('无法查询已运行的 App：ps 退出码 ' + str(table.returncode))
    for line in table.stdout.splitlines():
        parts = line.split(None, 1)
        if len(parts) == 2 and parts[1].strip().endswith(APP_SUFFIX):
            try:
                found.setdefault(int(parts[0]), parts[1].strip())
            except ValueError as exc:
                raise RuntimeError('无法解析进程列表') from exc
    return found


def default_service_running():
    """True/False for a service on the real data directory; None when the table cannot answer."""
    try:
        table = subprocess.run(['/bin/ps', '-axo', 'command='], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if table.returncode != 0:
        return None
    return any('service-launch.py' in line and DEFAULT_SERVICE_MARKER in line
               for line in table.stdout.splitlines())


def require_no_app():
    """Refuse to start when an Anpai window or a real-data service may exist.

    Every part must answer. An unknown state refuses, exactly like the milestone run does.
    """
    require(not anpai_processes(), '已有 Anpai App 运行，拒绝启动试用')
    require(default_service_running() is False, '检测到正式数据目录的服务在运行或状态不明，拒绝启动试用')


def call(service, method, path, body=None, *, key=None, lease=None, if_match=None, session=None):
    headers = {}
    if key is not None:
        headers['Idempotency-Key'] = key
    if lease is not None:
        headers['X-Anpai-Lease'] = lease['lease_id']
        headers['X-Anpai-Fence'] = str(lease['generation'])
    if if_match is not None:
        headers['If-Match'] = f'"{if_match}"'
    if session is not None:
        headers['X-Anpai-Session'] = session
    return service.request(method, path, body, headers)


def expect(status, value, wanted, action):
    if status in wanted:
        return value
    error = value.get('error') if isinstance(value, dict) else None
    error = error if isinstance(error, dict) else {}
    detail = ' '.join(part for part in (error.get('code'), error.get('message')) if isinstance(part, str))
    raise RuntimeError(f'{action}失败：HTTP {status}' + (f' {detail}' if detail else ''))


def plan():
    """The fake scripts and the messages that select them, built once and shared by both modes."""
    scripts, rounds = [], []
    for n in range(1, LONG_ROUNDS + 1):
        prompt = f'示例第 {n:02d} 轮：第 {(n - 1) % len(REPLIES) + 1} 种排版'
        if n == INTERRUPTED_ROUND:
            steps = [{'stream': '正在整理第 {n} 条要点，稍等……\n', 'interval': .3, 'count': 400}]
        else:
            steps = []
            if n in TOOL_ROUNDS:
                steps.append({'run': ['/bin/echo', f'合成工具回执：第 {n:02d} 轮']})
            steps.append({'text': REPLIES[(n - 1) % len(REPLIES)].replace('{n}', f'{n:02d}'), 'split': 160})
            steps.append({'result': 'success'})
        scripts.append({'match': f'示例第 {n:02d} 轮', 'steps': steps})
        rounds.append({'n': n, 'prompt': prompt, 'interrupted': n == INTERRUPTED_ROUND})
    scripts.append({'match': STREAM_PROMPT, 'steps': [
        {'stream': '第 {n} 行：正在整理第二批要点，先别打断……\n', 'interval': STREAM_INTERVAL,
         'count': STREAM_LINES}]})
    scripts.append({'match': HANDED_BACK_TITLE, 'steps': [
        {'text': '（合成交回）已完成核对：窄窗口布局、要你定默认推荐项与流式帧率回归清单均已整理，等待本人验收。\n'},
        {'result': 'success'}]})
    return scripts, rounds


def test_config(scripts):
    return {
        'fake': {'supervisor_capabilities': SUPERVISOR_CAPABILITIES, 'scripts': scripts,
                 'default': {'steps': [{'text': '（合成夹具）收到，稍后整理。\n'}, {'result': 'success'}]}},
        'recovery_interval': .2,
    }


def open_service(root, app, scripts):
    service = Service(root, app)
    service.config.write_text(json.dumps(test_config(scripts), ensure_ascii=False))
    service.config.chmod(0o600)
    return service


def start_isolated(service):
    """The fake connector will not spawn a child while CI is set.

    The window gate still refuses CI before any App launch. This only keeps that variable out of
    the isolated service, whose real CLI path is already replaced with a path that does not exist.
    """
    saved = os.environ.pop('CI', None)
    try:
        service.start()
    finally:
        if saved is not None:
            os.environ['CI'] = saved


def worker(name, studio):
    return {**supervisor(), 'name': name, 'avatar': name[-1], 'type': 'worker',
            'mode': 'oneshot', 'studio': studio}


def create_bot(service, definition):
    status, bot = call(service, 'POST', '/v1/bots', definition, key=unique())
    expect(status, bot, (201,), '创建成员')
    return bot


def create_session(service, bot, workdir):
    status, session = call(service, 'POST', '/v1/sessions', {'bot_id': bot['id'], 'workdir': workdir}, key=unique())
    expect(status, session, (201,), '创建会话')
    return session


def acquire(service, session_id):
    status, lease = call(service, 'POST', f'/v1/sessions/{session_id}/lease/acquire',
                         {'holder': 'window'}, key=unique())
    expect(status, lease, (201,), '取得输入权')
    require(lease.get('can_write') is True and lease.get('lease_id') and lease.get('generation'),
            '输入权不可写')
    return lease


def release(service, session_id, lease):
    status, value = call(service, 'POST', f'/v1/sessions/{session_id}/lease/release',
                         {'lease_id': lease['lease_id'], 'generation': lease['generation']}, key=unique())
    if status != 201:
        print('提示：释放输入权失败 HTTP ' + str(status) + '，30 秒后自然过期', file=sys.stderr)


def save_text(service, text):
    status, ref = call(service, 'POST', '/v1/content', {'text': text, 'media_type': 'text/plain'}, key=unique())
    expect(status, ref, (201,), '保存夹具正文')
    return ref


def send(service, session, bot, text, lease):
    ref = save_text(service, text)
    body = {'mid': unique(), 'thread': session['id'], 'to': bot['id'], 'kind': 'question', 'body_ref': ref}
    status, receipt = call(service, 'POST', f"/v1/sessions/{session['id']}/messages", body,
                           key=unique(), lease=lease)
    expect(status, receipt, (201,), '发送夹具消息')
    return receipt['turn']['id']


def interrupt(service, session_id, lease):
    status, value = call(service, 'POST', f'/v1/sessions/{session_id}/interrupt', None,
                         key=unique(), lease=lease)
    expect(status, value, (201,), '打断这一轮')


def wait_turn(service, session_id, turn_id, states, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status, view = call(service, 'GET', f'/v1/sessions/{session_id}/turns/{turn_id}')
        if status == 200 and view.get('state') in states:
            return view
        if status != 200:
            raise RuntimeError(f'读取回合状态失败：HTTP {status}')
        time.sleep(.1)
    last = view.get('state') if isinstance(view, dict) else status
    reason = turn_error(service, turn_id)
    raise RuntimeError('等待回合状态超时：' + '/'.join(states) + '，最后是 ' + str(last)
                       + ('，原因 ' + reason if reason else ''))


def turn_error(service, turn_id):
    """The stored failure payload, so a seed timeout says why instead of only the state."""
    try:
        sys.path.insert(0, str(ROOT))
        from core.backend import ledger
        store = ledger(service.data)
        try:
            rows = store._conn.execute(
                "SELECT kind, payload FROM turn_events WHERE turn_id=? ORDER BY seq", (turn_id,)).fetchall()
        finally:
            store.close()
    except (OSError, RuntimeError):
        return ''
    interesting = [row[0] + ':' + row[1] for row in rows if row[0] in ('error', 'done')]
    return ' | '.join(interesting or [row[0] for row in rows])[:500]


def seed_long(service, bot, session, rounds):
    interrupted = None
    for item in rounds:
        print(f"灌长会话：第 {item['n']:02d}/{LONG_ROUNDS} 轮", flush=True)
        lease = acquire(service, session['id'])
        turn = send(service, session, bot, item['prompt'], lease)
        if item['interrupted']:
            time.sleep(2.4)
            interrupt(service, session['id'], lease)
            wait_turn(service, session['id'], turn, ('interrupted',), 45)
            interrupted = turn
        else:
            wait_turn(service, session['id'], turn, ('succeeded',), 180)
        release(service, session['id'], lease)
    require(interrupted is not None, '长会话没有已停止的一轮')
    return interrupted


def seed_stream(service, bot, session):
    lease = acquire(service, session['id'])
    turn = send(service, session, bot, STREAM_PROMPT, lease)
    time.sleep(1.5)
    view = service.get(f"/v1/sessions/{session['id']}/turns/{turn}")
    require(view['state'] == 'running', '流式回合没有持续运行')
    release(service, session['id'], lease)
    return turn


def seed_events(data_dir, events):
    """HTTP intake needs a running plugin host this fixture does not have.

    The records are still real ledger events: the service is stopped first, each row is written
    through the same store methods intake uses, and the service is started again afterwards.
    """
    sys.path.insert(0, str(ROOT))
    from core.backend import ledger
    from core.backend.events import atomic
    from core.backend.registry import LOCAL
    from core.intake.content import ContentFiles
    store = ledger(data_dir)
    files = ContentFiles(Path(data_dir))
    saved = []
    try:
        for source, sender, text, triage in events:
            with atomic(store):
                ref = files.save(text)
                store.put_content(ref['sha256'], ref['path'], LOCAL)
                event = store.record_event('e-' + unique(), source, sender, ref,
                                           'ux-hand-' + unique(), 'external')
                if triage is not None:
                    event = store.set_event_processing(
                        event['id'], {'stage': 'triaged', 'status': 'pending'}, triage=triage)
                saved.append(event)
    finally:
        store.close()
    return saved


def mark_answered(data_dir, decision_id, answer):
    """One already answered decision: the signed bridge cannot be driven headlessly.

    The ledger trigger accepts only a registered human principal with via='mac_signed'; 'local' is
    the window bearer this service already registered, so the record looks like a real answer.
    """
    sys.path.insert(0, str(ROOT))
    from core.backend import ledger
    from core.backend.events import atomic
    from core.backend.registry import LOCAL
    store = ledger(data_dir)
    try:
        with atomic(store):
            store.answer_decision(decision_id, answer, LOCAL, 'mac_signed')
            store.append_stream_event('decision.answered', store.get_decision(decision_id))
    finally:
        store.close()


def wait_run(service, run_id, states, timeout=30):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        status, view = call(service, 'GET', f'/v1/runs/{run_id}')
        if status == 200 and view.get('status') in states:
            return view
        if status != 200:
            raise RuntimeError(f'读取执行状态失败：HTTP {status}')
        last = view.get('status')
        time.sleep(.1)
    raise RuntimeError('等待执行状态超时：' + '/'.join(states) + '，最后是 ' + str(last))


def seed_handed_back(service, task, executor):
    """Run a real fake execution and hand-back on `task`, then move it to waiting for owner review."""
    worker_session = create_session(service, executor, executor['studio'])
    spec = executor['executors'][0]
    status, run = call(service, 'POST', '/v1/runs', {
        'task_id': task['id'],
        'executor': executor['id'],
        'session_id': worker_session['id'],
        'bot_version': executor['version'],
        'model': spec['model'],
        'effort': spec['effort'],
        'task_revision': task['revision'],
    }, key=unique())
    expect(status, run, (201,), '派发待验收夹具活')
    run = wait_run(service, run['id'], ('done',), timeout=30)
    status, task = call(service, 'PATCH', '/v1/tasks/' + task['id'], {'state': 'waiting'},
                        key=unique(), if_match=task['revision'])
    expect(status, task, (200,), '推进已交回活到待验收')
    return task, run, worker_session


def seed_all(service, rounds):
    lead = create_bot(service, supervisor())
    executors = [create_bot(service, worker(name, studio))
                 for name, studio in (('执行者甲', 'work-a'), ('执行者乙', 'work-b'))]
    for studio in ('work-a', 'work-b'):
        (service.workspace / studio).mkdir(exist_ok=True)
    decisions = []
    for context, options, recommend in DECISIONS:
        status, decision = call(service, 'POST', '/v1/decisions',
                                {'context': context, 'options': options, 'recommend': options[recommend]},
                                key=unique())
        expect(status, decision, (201,), '创建决定')
        decisions.append(decision)
    tasks = []
    handed_back_index = None
    for index, (title, change, state) in enumerate(TASKS):
        status, task = call(service, 'POST', '/v1/tasks',
                            {'title': title, 'owner_bot': lead['id'], 'change': change}, key=unique())
        expect(status, task, (201,), '创建活')
        # waiting is not reachable from new; the ledger only allows new -> running -> waiting.
        if state != 'new':
            status, task = call(service, 'PATCH', '/v1/tasks/' + task['id'], {'state': 'running'},
                                key=unique(), if_match=task['revision'])
            expect(status, task, (200,), '推进活到进行中')
        if state == 'waiting':
            status, task = call(service, 'PATCH', '/v1/tasks/' + task['id'], {'state': 'waiting'},
                                key=unique(), if_match=task['revision'])
            expect(status, task, (200,), '推进活到等待中')
        if state == 'handed_back':
            handed_back_index = index
        tasks.append(task)
    # The signed answer and the event rows are ledger facts: stop, write, start again. Every session
    # is created after that restart, so none of them is left in a recovered state.
    service.stop()
    mark_answered(service.data, decisions[2]['id'], decisions[2]['options'][1])
    events = seed_events(service.data, EVENTS)
    start_isolated(service)
    handed_back_task, handed_back_run, worker_session = seed_handed_back(
        service, tasks[handed_back_index], executors[0])
    tasks[handed_back_index] = handed_back_task
    long = create_session(service, lead, 'ui')
    empty = create_session(service, lead, 'ui')
    interrupted = seed_long(service, lead, long, rounds)
    stream = create_session(service, lead, 'ui')
    return {'service': service, 'lead': lead, 'executors': executors, 'long': long, 'empty': empty,
            'stream': stream, 'worker_session': worker_session, 'interrupted_turn': interrupted,
            'stream_turn': seed_stream(service, lead, stream), 'decisions': decisions, 'tasks': tasks,
            'handed_back_task': handed_back_task, 'handed_back_run': handed_back_run,
            'rounds': rounds, 'events': events}


def verify(seeded):
    service = seeded['service']
    bots = service.get('/v1/bots')['items']
    require(len(bots) == 3, '成员数不是 3')
    require([bot['type'] for bot in bots].count('supervisor') == 1, '主管不是 1 位')
    require([bot['type'] for bot in bots].count('worker') == 2, '执行者不是 2 位')
    sessions = service.get('/v1/sessions')['items']
    require(len(sessions) == 4, '会话数不是 4')
    require(all(item['state'] not in ('unknown', 'ended') for item in sessions),
            '有会话停在不可用的恢复状态')
    messages = service.get(f"/v1/sessions/{seeded['long']['id']}/messages?after=0&limit=100")['items']
    require(len(messages) >= 2 * (LONG_ROUNDS - 1), '长会话的轮次不足')
    require(not service.get(f"/v1/sessions/{seeded['empty']['id']}/messages?after=0&limit=100")['items'],
            '空会话不为空')
    turn = service.get(f"/v1/sessions/{seeded['long']['id']}/turns/{seeded['interrupted_turn']}")
    require(turn['state'] == 'interrupted', '已停止的一轮不是 interrupted')
    require(isinstance(turn.get('duration_ms'), int) and turn['duration_ms'] >= 0, '已停止的一轮没有用时')
    stream_turn = service.get(f"/v1/sessions/{seeded['stream']['id']}/turns/{seeded['stream_turn']}")
    require(stream_turn['state'] == 'running', '流式回合没有在运行')
    decisions = service.get('/v1/decisions')['items']
    require(len(decisions) == 3 and [item['state'] for item in decisions].count('open') == 2,
            '要你定不是 2 条待定')
    answered = [item for item in decisions if item['state'] == 'answered']
    require(len(answered) == 1 and answered[0]['answer'], '已定的那条没有答复')
    events = service.get('/v1/events')['items']
    require(len(events) >= 3, '事件不足 3 条')
    require(any(item.get('triage') for item in events) and any(not item.get('triage') for item in events),
            '事件没有同时覆盖已分诊和未分诊')
    tasks = service.get('/v1/tasks')['items']
    states = sorted(item['state'] for item in tasks)
    require(states == ['running', 'waiting', 'waiting'], '活不是进行中 1 + 等待/待验收 2')
    handed = seeded['handed_back_task']
    handed_runs = service.get(f"/v1/tasks/{handed['id']}/runs")['items']
    require(len(handed_runs) == 1 and handed_runs[0]['status'] == 'done', '待验收的活没有已结束的真实执行')
    handoffs = [row for row in service.get(f"/v1/sessions/{handed_runs[0]['session_id']}/messages?after=0&limit=50")['items']
                if row.get('turn_id') == handed_runs[0]['id'] and row['message']['kind'] == 'handoff']
    require(len(handoffs) == 1, '待验收的活没有真实交回落账')
    owner_reviews = service.get(f"/v1/tasks/{handed['id']}/owner-reviews")
    require(owner_reviews['awaiting'] is True and owner_reviews['run_watermark'] > 0
            and not owner_reviews['items'], '待验收的活未处于等待本人验收态')
    require(not service.get(f"/v1/tasks/{handed['id']}/reviews")['items'],
            '待验收的活已有独立验收记录')


def describe(seeded):
    return [
        '灌入的合成数据：',
        '- 成员 3 位：主管 1、执行 2（fake/fixture，真实 CLI 路径替换成不存在的路径）',
        f'- 会话 4 个：主管长会话 {LONG_ROUNDS} 轮（其中 1 轮已停止，账本记了用时）、流式会话（约 '
        f'{round(STREAM_LINES * STREAM_INTERVAL)} 秒）、空会话、执行者交回会话',
        '- 要你定 3 条：待定 2、已定 1',
        f"- 事件 {len(seeded['events'])} 条（合成来源与发送者；2 条已分诊、1 条未分诊）",
        '- 活 3 件：进行中 1、等待中 1（尚无交回）、待验收 1（已真实交回落账，可点「通过 / 要求返工」）',
    ]


def keep_service_log(root):
    """Keep the tail of this round's service log in a private file of its own.

    Never a fixed path: an earlier round's log must not be overwritten by a later failure.
    """
    log = Path(root) / 'service.log'
    if not log.is_file():
        return None
    fd, name = tempfile.mkstemp(prefix='anpai-hand-service-', suffix='.log', dir='/private/tmp')
    with os.fdopen(fd, 'wb') as out:
        out.write(log.read_bytes()[-200000:])
    print('服务日志已留在 ' + name, file=sys.stderr)
    return Path(name)


def dry_run():
    require_macos()
    require_liang()
    scripts, rounds = plan()
    root = Path(tempfile.mkdtemp(prefix='anpai-hand-', dir='/private/tmp'))
    app, service = root / 'Anpai.app', None
    try:
        subprocess.run([str(ROOT / 'scripts/package/build-app.sh'), str(app)], cwd=ROOT, check=True)
        service = open_service(root, app, scripts)
        start_isolated(service)
        seeded = seed_all(service, rounds)
        verify(seeded)
        for line in describe(seeded):
            print(line)
        print('服务控制口：' + str(seeded['service'].data / 'run/test/control.sock'))
        print('夹具目录：' + str(root))
        print('无窗口自测完成：未启动 App，未写冷却记录。')
        return 0
    except BaseException:
        keep_service_log(root)
        raise
    finally:
        if service is not None:
            service.close()
        time.sleep(.3)
        shutil.rmtree(root, ignore_errors=True)


def write_state(payload):
    private_dir(SHARED)
    path = SHARED / STATE_NAME
    temporary = path.with_name(f'.{STATE_NAME}.{os.getpid()}.tmp')
    payload = {**payload, 'written_at': time.time()}
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'w') as out:
            json.dump(payload, out, ensure_ascii=False)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink(missing_ok=True)


def read_state():
    path = SHARED / STATE_NAME
    try:
        if path.is_symlink():
            return None
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def clear_state(fixture):
    state = read_state()
    if state is not None and state.get('fixture') == str(fixture):
        (SHARED / STATE_NAME).unlink(missing_ok=True)


def launch(app, service, log, frame_log):
    """open -g asks LaunchServices not to bring the window forward; -n starts a new instance.

    -W is omitted on purpose: it would block until the window quits, and this process still has
    to print the PID and wait for Ctrl-C itself. Logs go to the fixture so the window has no tty.

    The frame log must live inside this round's fixture: the App clears it at startup, so the
    milestone's tests/ui/results/LAST-FRAMES.jsonl must never be handed to this window.
    """
    frame_log = Path(frame_log)
    require(frame_log.is_absolute() and frame_log.is_relative_to(Path(app).parent),
            '帧记录必须写在本轮夹具目录里')
    args = ['/usr/bin/open', '-g', '-n', '--stdout', str(log), '--stderr', str(log)]
    environment = {**service.app_env(), 'ANPAI_FRAME_LOG': str(frame_log)}
    for key in ('ANPAI_TEST_MODE', 'ANPAI_PACKAGE_TEST_MODE', 'ANPAI_DATA_DIR', 'ANPAI_API_PORT',
                'ANPAI_WORKSPACE', 'PYTHONDONTWRITEBYTECODE', 'ANPAI_FRAME_LOG'):
        args += ['--env', f'{key}={environment[key]}']
    args.append(str(app))
    result = subprocess.run(args, capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip() or f'open 退出码 {result.returncode}'
        raise RuntimeError('无法启动 App：' + detail)


def wait_launched(app, timeout=45):
    target = str(app / 'Contents/MacOS/Anpai')
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        running = anpai_processes()
        ours = [pid for pid, exe in running.items() if exe == target]
        if ours:
            require(len(running) == 1, '启动后出现多个 Anpai 进程，拒绝继续')
            return ours[0]
        time.sleep(.25)
    raise RuntimeError(f'App 未在 {timeout} 秒内出现')


class Interrupted(RuntimeError):
    """A stop signal arrived before the window was handed over."""


class Signals:
    """SIGINT and SIGTERM are recorded for the whole startup cycle, not only while waiting.

    A signal received before the App PID is known must not skip the ending: the App may already
    have started, so the recorded signals are read again when the round is settled.
    """

    def __init__(self):
        self.received = []
        self.previous = {}

    def __enter__(self):
        for number in (signal.SIGINT, signal.SIGTERM):
            self.previous[number] = signal.signal(number, self._record)
        return self

    def _record(self, signum, _frame):
        self.received.append(signum)

    def __exit__(self, *_):
        for number, handler in self.previous.items():
            signal.signal(number, handler)
        self.previous = {}

    def check(self):
        if self.received:
            raise Interrupted('收到停止信号，本次启动中止')


def signal_process(pid, signum):
    """Signal exactly one PID this launcher has identified as its own App."""
    try:
        os.kill(pid, signum)
    except ProcessLookupError:
        pass


def settle_app(executable, pid, signals, *, ask, grace=20, start=None):
    """Wait until this round's App is gone. True only when nothing of ours is left running.

    The App is looked up by PID and by the process tables, so a window that started before the
    PID was read is still found and asked to quit. Each process is watched through the kernel and
    every signal is preceded by a fresh identity check, so a PID that has been handed to another
    process is never signalled. An unreadable process state raises: unknown is never treated as
    gone.
    """
    identities = {}
    if pid is not None:
        if start is not None:
            identities[pid] = tuple(start)
        elif process_executable(pid) == executable:
            found = process_start_time(pid)
            if found is not None:
                identities[pid] = found
    for other, path in anpai_processes().items():
        if path == executable and other not in identities:
            found = process_start_time(other)
            if found is not None:
                identities[other] = found
    if not identities:
        return True
    watches = {item: ProcessWatch(item, executable, value) for item, value in identities.items()}
    try:
        asked_at = forced_at = None
        while True:
            alive = [watch for watch in watches.values() if not watch.gone_now()]
            if not alive:
                return not [item for item, path in anpai_processes().items() if path == executable]
            names = ', '.join(str(watch.pid) for watch in alive)
            if forced_at is not None:
                if time.monotonic() - forced_at > grace:
                    raise RuntimeError('App 未在强制结束后退出（PID ' + names + '）')
            elif len(signals.received) >= 2:
                forced_at = time.monotonic()
                print('App 未响应退出请求，强制结束本轮 App 进程（PID ' + names + '）')
                for watch in alive:
                    watch.signal(signal.SIGKILL)
            elif (ask or signals.received) and asked_at is None:
                asked_at = time.monotonic()
                print('已请求 App 正常退出（PID ' + names + '）；再按一次 Ctrl-C 强制结束')
                for watch in alive:
                    watch.signal(signal.SIGTERM)
            time.sleep(.5)
    finally:
        for watch in watches.values():
            watch.close()


def wait_for_exit(pid, executable, signals, *, start=None):
    """Block until the window quits. A recorded signal asks it to quit normally first."""
    return settle_app(executable, pid, signals, ask=False, start=start)


def quiesce(executable, pid, signals, *, start=None):
    """Ask this round's App to quit and wait until it is gone, whatever signal was recorded."""
    return settle_app(executable, pid, signals, ask=True, start=start)


def settle_round(*, root, service, gate, started, executable, pid, signals, start=None):
    """Stop the service, record the cooldown and remove the fixture — only after the App is gone.

    Returns True when everything was cleaned up. When the App may still be running, or when that
    cannot be established, the service and the fixture are kept and nothing is recorded.
    """
    try:
        settled = quiesce(executable, pid, signals, start=start)
    except (OSError, RuntimeError) as exc:
        print('无法确认 App 是否已退出：' + str(exc), file=sys.stderr)
        settled = False
    if started and settled:
        gate.record('complete')
    elif started:
        print('App 仍在运行或状态不明；保留夹具和未完成的冷却记录。', file=sys.stderr)
    if not settled:
        print('保留夹具与服务：' + str(root), file=sys.stderr)
        return False
    if service is not None:
        service.close()
    clear_state(root)
    time.sleep(.3)
    shutil.rmtree(root, ignore_errors=True)
    return True


def trial():
    require_macos()
    with Signals() as signals:
        require_unlocked(announce=True)
        if os.environ.get('CI'):
            raise RuntimeError('CI 中禁止启动界面')
        require_no_app()
        scripts, rounds = plan()
        with Gate(HERE / '.state', SHARED) as gate:
            gate.check()
            require_liang()
            root = Path(tempfile.mkdtemp(prefix='anpai-hand-', dir='/private/tmp'))
            app = root / 'Anpai.app'
            executable = str(app / 'Contents/MacOS/Anpai')
            service, pid, start, started, finished = None, None, None, False, False
            try:
                subprocess.run([str(ROOT / 'scripts/package/build-app.sh'), str(app)], cwd=ROOT, check=True)
                signals.check()
                service = open_service(root, app, scripts)
                start_isolated(service)
                seeded = seed_all(service, rounds)
                verify(seeded)
                signals.check()
                require_no_app()
                require_unlocked()
                signals.check()
                gate.record('active')
                started = True
                launch(app, service, root / 'app.log', root / 'frames.jsonl')
                pid = wait_launched(app)
                start = process_start_time(pid)
                if start is None:
                    raise RuntimeError('App 启动后立刻消失，无法记录它的进程身份')
                require(default_service_running() is False, 'App 没有连上隔离服务，可能启动了正式服务')
                write_state({'fixture': str(root), 'app_pid': pid, 'app_executable': executable,
                             'app_start': list(start),
                             'control': str(service.data / 'run/test/control.sock'), 'port': service.port})
                print('安排试用已就绪（全部为合成数据）')
                for line in describe(seeded):
                    print(line)
                print('App PID：' + str(pid))
                print('服务控制口：' + str(service.data / 'run/test/control.sock'))
                print('服务地址：127.0.0.1:' + str(service.port))
                print('夹具目录：' + str(root))
                print('帧记录：' + str(root / 'frames.jsonl'))
                print('结束：另开终端运行 python3 tests/ui/hand.py --stop，或在这里按 Ctrl-C')
                print('焦点：用 open -g -n 启动，请求不置前。')
                finished = wait_for_exit(pid, executable, signals, start=start)
            finally:
                settled = settle_round(root=root, service=service, gate=gate, started=started,
                                       executable=executable, pid=pid, signals=signals, start=start)
                finished = finished and settled
            if finished:
                print('窗口已退出：服务已停止，冷却从此刻起算 10 分钟，夹具已清理。')
            return 0 if finished else 1


def round_app_executable(state):
    """The App path this launcher recorded, only when it is inside this round's own temp bundle.

    `--stop --force` must never signal a process it did not start, so a state file that names
    anything other than this round's `/private/tmp/anpai-hand-*/Anpai.app` executable is refused
    instead of guessed.
    """
    executable, fixture = state.get('app_executable'), state.get('fixture')
    if not isinstance(executable, str) or not isinstance(fixture, str):
        return None
    root = Path(fixture)
    if not (root.parent == Path('/private/tmp') and root.name.startswith('anpai-hand-')):
        return None
    return executable if executable == str(root / 'Anpai.app' / 'Contents' / 'MacOS' / 'Anpai') else None


def round_app_pids(pid, executable, timeout=10):
    """Every PID of this round's App that is still alive, from the kernel and the process tables.

    An unreadable process state raises: "cannot tell" is never reported as "gone", so a blocked
    window can never be mistaken for a finished one.
    """
    alive = []
    if process_executable(pid) == executable:
        alive.append(pid)
    for other, path in anpai_processes(timeout=timeout).items():
        if path == executable and other not in alive:
            alive.append(other)
    return alive


def wait_round_app_gone(pid, executable, timeout):
    """Poll until nothing of this round's App is left, inside the timeout. True only when confirmed.

    Each query gets the time that is left, so a slow process table can never stretch a 30 second
    wait past 30 seconds. When the time is up the answer is "not confirmed", never "gone".
    """
    deadline = time.monotonic() + timeout
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            return False
        if not round_app_pids(pid, executable, timeout=left):
            return True
        time.sleep(min(POLL_INTERVAL, max(0.0, deadline - time.monotonic())))


def wait_watch_gone(watch, timeout):
    """Poll one watched process until the kernel says that very process is gone."""
    deadline = time.monotonic() + timeout
    while True:
        if watch.gone_now():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(POLL_INTERVAL)


def recorded_app():
    """(pid, executable, start) of this round's App from the state file, or None after printing why.

    The recorded start time is what makes the PID safe to signal later: without it the number
    alone cannot tell this round's App from a process that inherited the PID.
    """
    state = read_state()
    if state is None:
        print('没有正在运行的安排试用窗口（找不到 ' + str(SHARED / STATE_NAME) + '）')
        return None
    pid = state.get('app_pid')
    if type(pid) is not int or not isinstance(state.get('app_executable'), str):
        print('试用还没启动到 App 阶段；请在前台终端按 Ctrl-C。')
        return None
    executable = round_app_executable(state)
    if executable is None:
        print('状态记录里的 App 路径不在本轮启动器的临时包里；未发任何信号。')
        return None
    start = state.get('app_start')
    if not (isinstance(start, list) and len(start) == 2 and all(type(item) is int for item in start)):
        print('状态记录里没有本轮 App 的启动时间，无法确认进程身份；未发任何信号。')
        return None
    return pid, executable, tuple(start)


def report_not_original(pid, executable):
    """The recorded PID no longer names this round's App. Say "gone" only after checking the bundle."""
    try:
        others = sorted(item for item, path in anpai_processes().items() if path == executable)
    except (OSError, RuntimeError) as exc:
        print('无法确认本轮 App 是否已退出：' + str(exc) + '；未发任何信号。')
        return 1
    if others:
        print('记录的 App 进程已不在，但本轮临时包里还有进程在跑（PID '
              + ', '.join(str(item) for item in others) + '）；' + IDENTITY_MESSAGE + '。')
        return 1
    print('已退出：记录的 App 进程已不在运行；前台终端会接着停服务、记冷却、清夹具。')
    return 0


def stop_running_trial():
    """Ask this round's App to quit and wait until it is really gone before saying so."""
    recorded = recorded_app()
    if recorded is None:
        return 1
    pid, executable, start = recorded
    watch = ProcessWatch(pid, executable, start)
    try:
        try:
            original = watch.is_original()
        except (OSError, RuntimeError) as exc:
            print('无法确认记录的 App 进程身份：' + str(exc) + '；未发任何信号。')
            return 1
        if not original:
            return report_not_original(pid, executable)
        if not watch.signal(signal.SIGTERM):
            print(IDENTITY_MESSAGE + '（PID ' + str(pid) + ' 已不是本轮记录的 App 进程）。')
            return 1
        print('已请求 App 正常退出（PID ' + str(pid) + '）；最多等 ' + str(STOP_WAIT) + ' 秒确认它真的退出。')
        try:
            gone = wait_round_app_gone(pid, executable, STOP_WAIT)
        except (OSError, RuntimeError) as exc:
            print('无法确认本轮 App 是否已退出：' + str(exc) + '；不当作已退出。')
            return 1
        if not gone:
            print(BLOCKED_MESSAGE)
            return 1
        print('已退出：本轮 App 进程已确认消失；前台终端会接着停服务、记冷却、清夹具。')
        return 0
    finally:
        watch.close()


def force_stop_running_trial():
    """SIGTERM then SIGKILL, and only ever to the process this launcher recorded for this round.

    Each signal is preceded by its own identity check, so a PID that was handed to another
    process after the previous check is never signalled.
    """
    recorded = recorded_app()
    if recorded is None:
        return 1
    pid, executable, start = recorded
    watch = ProcessWatch(pid, executable, start)
    try:
        try:
            original = watch.is_original()
        except (OSError, RuntimeError) as exc:
            print('无法确认记录的 App 进程身份：' + str(exc) + '；未发任何信号。')
            return 1
        if not original:
            return report_not_original(pid, executable)
        if not watch.signal(signal.SIGTERM):
            print(IDENTITY_MESSAGE + '（PID ' + str(pid) + ' 已不是本轮记录的 App 进程）。')
            return 1
        print('已向本轮 App 进程（PID ' + str(pid) + '）发 SIGTERM；' + str(FORCE_GRACE)
              + ' 秒后仍不退出就 SIGKILL。')
        gone = wait_watch_gone(watch, FORCE_GRACE)
        if not gone:
            if not watch.signal(signal.SIGKILL):
                print(IDENTITY_MESSAGE + '（PID ' + str(pid) + ' 已不是本轮记录的 App 进程；未发 SIGKILL）。')
                return 1
            gone = wait_watch_gone(watch, FORCE_GRACE)
        if not gone:
            print('强制结束后本轮 App 进程仍在（PID ' + str(pid) + '）；请手动确认。')
            return 1
        print('已强制结束本轮 App 进程（PID ' + str(pid) + '）；前台终端会接着停服务、记冷却、清夹具。')
        return 0
    except (OSError, RuntimeError) as exc:
        print('无法确认本轮 App 进程状态：' + str(exc) + '；不再发信号。')
        return 1
    finally:
        watch.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--stop', action='store_true', help='让正在运行的试用窗口正常退出，并确认它真的退出')
    parser.add_argument('--force', action='store_true',
                        help='与 --stop 一起用：只对本轮记录的 App PID 先 SIGTERM、5 秒后 SIGKILL')
    parser.add_argument('--seed-only', action='store_true', help='只建夹具和服务，不打开窗口')
    parser.add_argument('--dry-run', action='store_true', help='与 --seed-only 同义：无窗口自测')
    args = parser.parse_args()
    if args.force and not args.stop:
        parser.error('--force 只能和 --stop 一起用')
    try:
        if args.stop:
            return force_stop_running_trial() if args.force else stop_running_trial()
        if args.seed_only or args.dry_run:
            return dry_run()
        return trial()
    except (OSError, RuntimeError, subprocess.SubprocessError, KeyboardInterrupt) as exc:
        print('安排试用未完成：' + (str(exc) or type(exc).__name__), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
