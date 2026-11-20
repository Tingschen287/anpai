"""Single-window actions and result reporting."""
from dataclasses import dataclass
from datetime import datetime, timezone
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


class ResidualModal(CheckFailed):
    """Recovery could still see a modal after trying to dismiss it."""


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


@dataclass(frozen=True)
class Turn:
    bot_id: str
    session_id: str
    id: str


class UI:
    def __init__(self, ax, service, supervisor):
        self.ax, self.service, self.supervisor = ax, service, supervisor
        self.run_id = run_id()
        self.bot = None
        self.sessions = set()
        self.turns = {}
        self.notes = []

    def nodes(self, labels=()):
        result = self.ax.call('snapshot', labels=list(labels))
        return result.get('nodes', []) if result.get('ok') else []

    def matches(self, *texts, exact=False, identifier=None):
        request = {'texts': list(texts), 'exact': exact}
        if identifier is not None:
            request['id'] = identifier
        reply = self.ax.call('match', **request)
        return reply.get('matches', [False] * len(texts))

    def contains(self, text, *, exact=False):
        return self.matches(text, exact=exact)[0]

    def value_is(self, identifier, *values):
        return any(self.matches(*values, identifier=identifier))

    def wait_text(self, text, timeout=30, label='界面文本出现'):
        return wait_for(lambda: self.contains(text), label, timeout)

    def element(self, identifier=None, *, title=None, action=None):
        reply = self.ax.call('wait', id=identifier, title=title, action=action)
        return reply.get('node') if reply.get('ok') else None

    def press_once(self, identifier=None, title=None):
        return self.ax.call('press', id=identifier, title=title)

    def press(self, identifier=None, title=None, timeout=30):
        wait_for(lambda: self.press_once(identifier, title).get('ok') is True, identifier or title, timeout)

    def set(self, identifier, text):
        def applied():
            if self.value_is(identifier, text):
                return True
            reply = self.ax.call('set', id=identifier, value=text)
            return reply.get('ok') and self.value_is(identifier, text)
        wait_for(applied, identifier + ' 可写且值已更新')

    def set_bot_fields(self, fields):
        for identifier, text in fields.items():
            wait_for(lambda: self.ax.call('edit', id=identifier, value=text).get('ok') is True,
                     identifier + ' 可编辑')
        # Move focus off the last edited field before pressing the save button.
        wait_for(lambda: self.ax.call('focus_field', id='bot-name').get('ok') is True,
                 '保存前名称字段获得焦点')
        for identifier, text in fields.items():
            require(self.value_is(identifier, text), '保存前表单字段读回不一致：' + identifier)

    def send(self, text):
        require(self.bot is not None, '发送前尚未选择测试 bot')
        session = self.latest(self.bot)
        require(session is not None and session['id'] in self.sessions, '发送前尚未确认本轮会话')
        sid, bot_id = session['id'], self.bot['id']
        previous = {row['message']['mid'] for row in self.messages(sid)}
        self.set('conversation-input', text)
        self.press('conversation-send')

        def sent_turn():
            rows = [m for m in self.messages(sid) if m['message']['mid'] not in previous
                    and m['message']['to'] == bot_id and m.get('turn_id')
                    and self.content(m['message']['body_ref']) == text]
            require(len(rows) <= 1, '同一次发送产生了多个测试回合')
            if rows:
                return Turn(bot_id, sid, rows[0]['turn_id'])
            return None

        turn = wait_for(sent_turn, '服务读回本轮发送')
        self.turns[sid] = turn
        return turn

    def lead(self, bot):
        self.press('lead-' + bot['id'])
        self.bot = bot

    def recover(self):
        escaped = False
        for _ in range(5):
            reply = self.ax.call('dismiss')
            if reply.get('ok') is True:
                if reply.get('state') == 'clear':
                    break
            else:
                error = reply.get('error', '')
                require(error == 'MODAL_UNCLOSABLE' or error.startswith('AX_-'), '无法检查本轮窗口的弹层')
                if escaped:
                    raise ResidualModal('尝试 Esc 后弹层仍未关闭')
                escaped = True
                if self.ax.call('escape_modal').get('ok') is not True:
                    raise ResidualModal('本轮窗口的弹层无法通过 Esc 关闭')
            time.sleep(.15)
        else:
            reply = self.ax.call('dismiss', inspect_only=True)
            require(reply.get('ok') is True, '无法确认弹层已关闭')
            if reply.get('state') != 'clear':
                raise ResidualModal('弹层未关闭')
        self.press('section-conversation', timeout=8)
        self.lead(self.supervisor)
        wait_for(lambda: self.element('conversation-input') is not None, '恢复后回到会话', 8)

    def bot_sessions(self, bot):
        return [s for s in self.service.get('/v1/sessions')['items'] if s['bot_id'] == bot['id']]

    def latest(self, bot):
        return max(self.bot_sessions(bot), key=lambda s: s['started_at'], default=None)

    def open_session(self, bot, submit, *, resume_from=None):
        require(self.bot is not None and self.bot['id'] == bot['id'], '未选中要建会话的测试 bot')
        previous = {s['id']: s for s in self.bot_sessions(bot)}
        source = previous.get(resume_from)
        if resume_from is not None:
            require(resume_from in self.sessions and source and source['state'] == 'unknown'
                    and source['cli_session_id'], '续接前无法核对本轮旧会话')

        def created():
            sessions = [s for s in self.bot_sessions(bot) if s['id'] not in previous]
            require(len(sessions) <= 1, '一次新建或续接产生了多个会话')
            if not sessions:
                return None
            session = sessions[0]
            if source is not None:
                require(session['origin'] == 'human'
                        and all(session[key] == source[key]
                                for key in ('cli', 'cli_session_id', 'bot_version', 'workdir')),
                        '续接读回的新会话与本轮旧会话不匹配')
            return session

        if source is None:
            self.press(submit)
            session = wait_for(created, '服务读回新会话')
        else:
            session = self.confirm('resume', submit, created)
        self.sessions.add(session['id'])
        return session

    def turn_state(self, turn):
        return self.service.get(f'/v1/sessions/{turn.session_id}/turns/{turn.id}')['state']

    def running_owned(self, turn):
        if (turn is None or self.bot is None or self.bot['id'] != turn.bot_id
                or turn.session_id not in self.sessions or self.turns.get(turn.session_id) != turn):
            return False
        current = self.latest(self.bot)
        return bool(current and current['id'] == turn.session_id and self.turn_state(turn) == 'running')

    def visible_owned(self, turn):
        return (self.running_owned(turn)
                and self.ax.call('check_owned_turn', session_id=turn.session_id, turn_id=turn.id).get('ok') is True)

    def stop_turn(self, turn, timeout=8):
        wait_for(lambda: self.visible_owned(turn), '核对选中会话、活动回合与打断按钮的标识', timeout)
        reply = self.ax.call('stop_owned_turn', session_id=turn.session_id, turn_id=turn.id)
        require(reply.get('error') != 'TURN_IDENTITY_UNVERIFIED', '打断前无法再核对界面会话与回合标识')
        require(reply.get('ok') is True, '打断按钮点击失败')

    def restart_running_turn(self, turn):
        wait_for(lambda: self.visible_owned(turn), '重启前核对界面会话与回合标识', 8)
        self.service.stop()
        self.service.start()

    def ready(self, bot):
        if self.service.process is None or self.service.process.poll() is not None:
            self.service.start()
        self.press('section-conversation')
        self.lead(bot)

        def input_ready(session):
            # AXTextArea can report a settable value without AXEnabled while
            # the window still shows the composer for a pre-restart session.
            return (session['id'] in self.sessions and session['state'] == 'idle'
                    and not self.element('conversation-start')
                    and self.contains('· 空闲', exact=True)
                    and self.element('conversation-input', action='set'))

        def input_state():
            current = self.latest(bot)
            if current is None or current['state'] in ('unknown', 'ended'):
                if self.element('conversation-start', action='press'):
                    return 'start'
            elif input_ready(current):
                return 'ready'
            return None

        try:
            state = wait_for(input_state, '既有会话就绪', 3)
        except CheckFailed:
            session = self.latest(bot)
            turn = self.turns.get(session['id']) if session else None
            if self.visible_owned(turn):
                self.stop_turn(turn)
            state = wait_for(input_state, '会话可写或可新建', 15)
        if state == 'start':
            opened = self.open_session(bot, 'conversation-start')

            def opened_input_ready():
                current = self.latest(bot)
                return current is not None and current['id'] == opened['id'] and input_ready(current)

            wait_for(opened_input_ready, '新会话可写', 35)
        current = self.latest(bot)
        require(current is not None and current['id'] in self.sessions, '就绪会话不属于本轮')

    def decision(self, context):
        return next((d for d in self.service.get('/v1/decisions')['items'] if d['context'] == context), None)

    def messages(self, sid):
        return self.service.get(f'/v1/sessions/{sid}/messages?after=0&limit=100')['items']

    def content(self, ref):
        return self.service.get('/v1/content/' + ref['sha256'])['text']

    def reply(self, turn, expected):
        def found():
            following = (self.content(row['message']['body_ref']) for row in self.messages(turn.session_id)
                         if row.get('turn_id') == turn.id and row['message']['to'] != turn.bot_id)
            return expected in ''.join(following)
        wait_for(found, '保存本轮对应的回复')

    def tool_receipt(self, turn, cursor, expected):
        epoch, after = cursor['epoch'], cursor['high_watermark']

        def found():
            nonlocal after
            page = self.service.get(f'/v1/stream/events?epoch={epoch}&after={after}&limit=100')
            for event in page['items']:
                after = event['seq']
                data = event['data']
                if (event['type'] == 'session.turn_event' and data['session_id'] == turn.session_id
                        and data['turn_id'] == turn.id and data['kind'] == 'tool_result' and not data['late']):
                    result = data['payload']
                    if result.get('is_error') is False and result.get('content', '').strip() == expected:
                        return True
            return False

        wait_for(found, '本轮工具事件包含成功回执', 50)

    def confirm(self, flow, submit, receipt):
        require(self.ax.call('arm_confirmation', trigger=flow).get('ok') is True, '无法记录提交前弹层')
        self.press(submit)
        wait_for(lambda: self.ax.call('modal').get('ok') is True, '提交后没出现弹层', 12)

        def clicked():
            reply = self.ax.call('confirm')
            error = reply.get('error', '')
            if error == 'MODAL_NOT_FOUND':
                raise CheckFailed('确认时找不到匹配的弹层')
            # The native action can take effect even if AX reports an error.
            if reply.get('ok') is True or error.startswith('AX_'):
                return reply
            return None

        reply = wait_for(clicked, '弹层里找不到按钮', 12)
        label = '确认后服务未确认结果' if reply.get('ok') is True else '确认点击回执异常，服务未确认结果'
        return wait_for(receipt, label)

    def answer(self, decision, index):
        self.press('decisions')
        self.wait_text(decision['context'], label='当前决定题目')
        self.press(f"decision-{decision['id']}-option-{index}")

        def signed_answer():
            saved = self.decision(decision['context'])
            return bool(saved and saved['id'] == decision['id'] and saved['state'] == 'answered'
                        and saved['answer'] == decision['options'][index]
                        and saved.get('answered_via') == 'mac_signed' and saved.get('answered_by'))

        self.confirm('decision', f"decision-{decision['id']}-submit", signed_answer)
        self.wait_text('已验证', label='界面显示已验证')


class Suite:
    def __init__(self, ui, service):
        self.ui, self.service, self.rows, self.ok = ui, service, [], {}
        self.stop_reason = None

    def window_failure(self, tree):
        error = tree.get('error')
        if error in ('INVALID_APP', 'BINDING_EXPIRED', 'BINDING_UNAVAILABLE'):
            problem = '暂无法验证' if error == 'BINDING_UNAVAILABLE' else '已失效'
            stage = ' / ' + tree['stage'] if 'stage' in tree else ''
            self.stop_reason = f'本轮 App 的 AX 绑定{problem}，提前结束本轮'
            return f'本轮 App 的 AX 绑定{problem}（{error}{stage}）'
        nodes = tree.get('nodes', [])
        if error == 'WINDOW_NOT_FOUND' or (error is None and len(nodes) == 1 and nodes[0].get('role') == 'AXApplication'):
            self.stop_reason = '窗口不可见，提前结束本轮'
            return '窗口不可见（可能锁屏或熄屏）'
        return None

    def failure(self, name, title, exc, *, ax=None):
        if self.ui:
            ax = self.ui.ax
        stamp = self.ui.run_id if self.ui else run_id()
        detail = str(exc) if isinstance(exc, CheckFailed) else type(exc).__name__
        evidence, tree = record(RESULTS, stamp, name, self.service, ax)
        detail = self.window_failure(tree) or detail
        self.ok[name] = False
        return (name, title, '失败', detail, '脱敏元素树', evidence)

    def run(self, name, action, *, limitations=None):
        title, depends = STEPS[name]
        if self.stop_reason:
            self.rows.append((name, title, '未执行', self.stop_reason, '无', '无'))
            self.ok[name] = False
            return
        blocked = [item for item in depends if not self.ok.get(item)]
        if blocked:
            self.rows.append((name, title, '未执行', '依赖未通过：' + '、'.join(blocked), '无', '无'))
            self.ok[name] = False
            return
        self.ui.notes.clear()
        try:
            detail = action()
        except Exception as exc:
            row = self.failure(name, title, exc)
            if not self.stop_reason:
                try:
                    self.ui.recover()
                except Exception as recovery:
                    evidence, tree = record(RESULTS, self.ui.run_id, name + '-recovery', self.service, self.ui.ax)
                    detail = str(recovery) if isinstance(recovery, CheckFailed) else type(recovery).__name__
                    if isinstance(recovery, ResidualModal):
                        self.stop_reason = '上一步残留弹层，提前结束本轮'
                    detail = self.window_failure(tree) or detail
                    row = (*row[:3], row[3] + '；界面恢复失败：' + detail, row[4], row[5] + '，' + evidence)
        else:
            self.ok[name] = True
            status = '部分通过' if detail.startswith('部分：') else '通过'
            row = (name, title, status, detail, '无', '无')
        notes = [*self.ui.notes, limitations] if limitations else self.ui.notes
        self.rows.append((*row[:3], '；'.join([row[3], *notes]), *row[4:]))

    def report(self, normal_exit, *, exit_detail=None):
        exit_detail = exit_detail or ('正常退出。' if normal_exit else '未确认正常退出。')
        lines = ['# 单窗口界面测试结果', '',
                 '时间：' + datetime.now(timezone.utc).isoformat(timespec='seconds'), '',
                 '本轮为隔离 E1 fake。' + exit_detail + 'fake 固定答复不能证明真实模型的语义记忆。', '',
                 '| 编号 | 内容 | 结果 | 证据与限制 | 界面证据 | 失败现场 |', '|---|---|---|---|---|---|']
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
