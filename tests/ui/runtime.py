"""Single-window actions and result reporting."""
from datetime import datetime, timezone
import subprocess
import tempfile
import time
from pathlib import Path

from evidence import record
from harness import HERE

RESULTS = HERE / 'results'
STEPS = {
    'm1-2': ('默认主管', ()),
    'm1-3': ('对话与流式', ()),
    'm1-4': ('要你定与签名答复', ()),
    'm1-5': ('打断', ()),
    'm1-6': ('外来文字', ()),
    'm1-7': ('冒充答复', ()),  # Creates its own open decision.
    'm1-8': ('服务重启与续接', ()),
    'new-session': ('新建会话', ()),
    'm2-19': ('bot 列表与设置', ()),
    'm2-20': ('派活与看板', ()),
}


class CheckFailed(AssertionError):
    """The message is a fixed test label, safe to save in the report."""


def require(condition, label):
    if not condition:
        raise CheckFailed(label)


def wait_for(fn, what, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if value := fn():
            return value
        time.sleep(.15)
    raise CheckFailed('等待超时：' + what)


def run_id():
    return datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')


class UI:
    def __init__(self, ax, pid, service, supervisor):
        self.ax, self.pid, self.service, self.supervisor = ax, pid, service, supervisor
        self.screen = bool(ax.call('screen').get('trusted'))
        self.run_id = run_id()

    def nodes(self):
        result = self.ax.call('snapshot', pid=self.pid)
        return result.get('nodes', []) if result.get('ok') else []

    @staticmethod
    def texts(row):
        return (row.get(key, '') for key in ('title', 'description', 'value'))

    def contains(self, text):
        return any(text in value for row in self.nodes() for value in self.texts(row))

    def count(self, text):
        return sum(value.count(text) for row in self.nodes() for value in self.texts(row))

    def wait_text(self, text, timeout=30, label='界面文本出现'):
        return wait_for(lambda: self.contains(text), label, timeout)

    def element(self, identifier=None, *, title=None, action=None):
        reply = self.ax.call('wait', pid=self.pid, id=identifier, title=title, action=action)
        return reply.get('node') if reply.get('ok') else None

    def press(self, identifier=None, title=None, timeout=30):
        def act():
            return self.ax.call('press', pid=self.pid, id=identifier, title=title).get('ok') is True
        wait_for(act, identifier or title, timeout)

    def set(self, identifier, text):
        def applied():
            node = self.element(identifier, action='set')
            if node is not None and node.get('value', '') == text:
                return True
            reply = self.ax.call('set', pid=self.pid, id=identifier, value=text)
            if not reply.get('ok'):
                return False
            node = self.element(identifier, action='set')
            return node is not None and node.get('value', '') == text
        wait_for(applied, identifier + ' 可写且值已更新')

    def send(self, text):
        self.set('conversation-input', text)
        self.press('conversation-send')

    def screenshot(self, name):
        if not self.screen:
            return '未授权屏幕录制'
        response = self.ax.call('window_id', pid=self.pid)
        if not response.get('ok'):
            return '未找到测试窗口'
        path = RESULTS / (self.run_id + '-' + name + '.png')
        done = subprocess.run(['/usr/sbin/screencapture', '-x', '-l', str(response['window_id']), str(path)],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        if done.returncode or not path.exists() or path.stat().st_size == 0:
            path.unlink(missing_ok=True)
            return '窗口截图失败'
        return path.name

    def lead(self, bot):
        self.press('lead-' + bot['id'])

    def recover(self):
        for selector in ('bot-cancel', 'work-content-close'):
            if self.element(selector, action='press'):
                self.press(selector, timeout=3)
        for _ in range(3):
            if not self.ax.call('dismiss', pid=self.pid).get('ok'):
                break
            time.sleep(.15)
        self.press('section-conversation', timeout=8)
        self.lead(self.supervisor)
        wait_for(lambda: self.element('conversation-input'), '恢复后回到会话', 8)

    def latest(self, bot):
        sessions = self.service.get('/v1/sessions')['items']
        return max((s for s in sessions if s['bot_id'] == bot['id']),
                   key=lambda s: s['started_at'], default=None)

    def ready(self, bot):
        if self.service.process is None or self.service.process.poll() is not None:
            self.service.start()
        self.press('section-conversation')
        self.lead(bot)
        def input_state():
            if self.element('conversation-input', action='set'):
                return 'ready'
            if self.element('conversation-start', action='press'):
                return 'start'
            return None

        try:
            state = wait_for(input_state, '既有会话就绪', 3)
        except CheckFailed:
            if self.element('conversation-stop', action='press'):
                self.press('conversation-stop')
            try:
                state = wait_for(input_state, '会话可写或可新建', 12)
            except CheckFailed:
                # A prior failure can leave an unsettled turn or a lost lease. The
                # E1 restart makes it unknown, from which the window can start fresh.
                self.service.stop()
                self.service.start()
                state = wait_for(input_state, '隔离服务恢复后会话可用', 35)
        if state == 'start':
            self.press('conversation-start')
            wait_for(lambda: self.element('conversation-input', action='set'), '新会话可写', 35)

    def decision(self, context):
        return next((d for d in self.service.get('/v1/decisions')['items'] if d['context'] == context), None)

    def messages(self, sid):
        return self.service.get(f'/v1/sessions/{sid}/messages?after=0&limit=100')['items']

    def content(self, ref):
        return self.service.get('/v1/content/' + ref['sha256'])['text']

    def reply(self, bot, prompt, expected):
        sid = self.latest(bot)['id']

        def found():
            rows = [(m['message']['to'], self.content(m['message']['body_ref'])) for m in self.messages(sid)]
            positions = [i for i, (_, text) in enumerate(rows) if text == prompt]
            if not positions:
                return False
            following = []
            for recipient, text in rows[positions[-1] + 1:]:
                if recipient == bot['id']:
                    break
                following.append(text)
            return expected in ''.join(following)
        wait_for(found, '保存对应的回复')

    def answer(self, decision, index):
        self.press('decisions')
        self.wait_text(decision['context'], label='当前决定题目')
        self.press(f"decision-{decision['id']}-option-{index}")
        self.press(f"decision-{decision['id']}-submit")
        self.press('decision-confirm', title='确认答复', timeout=15)
        wait_for(lambda: self.decision(decision['context'])['state'] == 'answered', '签名答复')
        self.wait_text('已验证', label='界面显示已验证')


class Suite:
    def __init__(self, ui, service):
        self.ui, self.service, self.rows, self.ok = ui, service, [], {}

    def failure(self, name, title, exc, *, ax=None, pid=None):
        if self.ui:
            ax, pid = self.ui.ax, self.ui.pid
        stamp = self.ui.run_id if self.ui else run_id()
        detail = str(exc) if isinstance(exc, CheckFailed) else type(exc).__name__
        evidence = record(RESULTS, stamp, name, self.service, ax, pid)
        self.ok[name] = False
        return (name, title, '失败', detail, self.screenshot(name), evidence)

    def screenshot(self, name):
        if not self.ui:
            return '无'
        try:
            return self.ui.screenshot(name)
        except Exception:
            return '窗口截图失败'

    def run(self, name, action, *, limitations=None):
        title, depends = STEPS[name]
        blocked = [item for item in depends if not self.ok.get(item)]
        if blocked:
            self.rows.append((name, title, '未执行', '依赖未通过：' + '、'.join(blocked), '无', '无'))
            self.ok[name] = False
            return
        try:
            detail = action()
        except Exception as exc:
            row = self.failure(name, title, exc)
            try:
                self.ui.recover()
            except Exception as recovery:
                evidence = record(RESULTS, self.ui.run_id, name + '-recovery', self.service, self.ui.ax, self.ui.pid)
                detail = str(recovery) if isinstance(recovery, CheckFailed) else type(recovery).__name__
                row = (*row[:3], row[3] + '；界面恢复失败：' + detail, row[4], row[5] + '，' + evidence)
            if limitations:
                row = (*row[:3], row[3] + '；' + limitations, *row[4:])
            self.rows.append(row)
        else:
            self.ok[name] = True
            status = '部分通过' if detail.startswith('部分：') else '通过'
            if limitations:
                detail += '；' + limitations
            self.rows.append((name, title, status, detail, self.screenshot(name), '无'))

    def report(self, normal_exit):
        lines = ['# 单窗口界面测试结果', '',
                 '时间：' + datetime.now(timezone.utc).isoformat(timespec='seconds'), '',
                 '本轮为隔离 E1 fake；一次启动，' + ('正常退出。' if normal_exit else '未确认正常退出。') +
                 'fake 固定答复不能证明真实模型的语义记忆。', '',
                 '| 编号 | 内容 | 结果 | 证据与限制 | 截图 | 失败现场 |', '|---|---|---|---|---|---|']
        lines.extend('| ' + ' | '.join(str(x).replace('|', '/').replace('\n', ' ') for x in row) + ' |'
                     for row in self.rows)
        with tempfile.NamedTemporaryFile(mode='w', dir=RESULTS, prefix='.LAST-RUN-', delete=False,
                                         encoding='utf-8') as stream:
            path = Path(stream.name)
            try:
                stream.write('\n'.join(lines) + '\n')
            except BaseException:
                path.unlink(missing_ok=True)
                raise
        path.replace(RESULTS / 'LAST-RUN.md')
