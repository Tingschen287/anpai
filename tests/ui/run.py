#!/usr/bin/env python3
"""Manual milestone test. A run owns exactly one App process and one normal quit."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

from fixture import FOREIGN, MARKER
from harness import AX, Gate, HELPER, HERE, ROOT, Service, clean_env, prepare_helper

RESULTS = HERE / 'results'


def wait_for(fn, what, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = fn()
        if value:
            return value
        time.sleep(.15)
    raise AssertionError('等待超时：' + what)


class UI:
    def __init__(self, ax, pid, service):
        self.ax, self.pid, self.service = ax, pid, service
        self.screen = bool(ax.call('screen').get('trusted'))
        self.run_id = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')

    def nodes(self):
        result = self.ax.call('snapshot', pid=self.pid)
        return result.get('nodes', []) if result.get('ok') else []

    def contains(self, text):
        return any(text in str(value) for row in self.nodes() for value in row.values())

    def count(self, text):
        return sum(str(value).count(text) for row in self.nodes() for value in row.values())

    def wait_text(self, text, timeout=30):
        return wait_for(lambda: self.contains(text), text, timeout)

    def press(self, identifier=None, title=None, timeout=30):
        def act():
            result = self.ax.call('press', pid=self.pid, id=identifier, title=title)
            return result.get('ok') is True
        wait_for(act, identifier or title, timeout)

    def send(self, text):
        def set_value():
            return self.ax.call('set', pid=self.pid, id='conversation-input', value=text).get('ok') is True
        wait_for(set_value, '输入框可写')
        self.press('conversation-send')

    def screenshot(self, name):
        if not self.screen:
            return '未授权屏幕录制'
        response = self.ax.call('window_id', pid=self.pid)
        if not response.get('ok'):
            return '未找到测试窗口'
        path = RESULTS / (self.run_id + '-' + name + '.png')
        done = subprocess.run(['/usr/sbin/screencapture', '-x', '-l', str(response['window_id']), str(path)],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if done.returncode or not path.exists() or path.stat().st_size == 0:
            path.unlink(missing_ok=True)
            return '窗口截图失败'
        return path.name

    def lead(self, bot):
        self.press('lead-' + bot['id'])

    def decision(self, context):
        return next((d for d in self.service.get('/v1/decisions')['items'] if d['context'] == context), None)

    def reply(self, bot, prompt, expected):
        sessions = self.service.get('/v1/sessions')['items']
        sid = max((s for s in sessions if s['bot_id'] == bot['id']), key=lambda s: s['started_at'])['id']
        def found():
            messages = self.service.get(f'/v1/sessions/{sid}/messages?after=0&limit=100')['items']
            rows = [(m['message']['to'], self.service.get('/v1/content/' + m['message']['body_ref']['sha256'])['text'])
                    for m in messages]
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
        self.wait_text(decision['context'])
        self.press(f"decision-{decision['id']}-option-{index}")
        self.press(f"decision-{decision['id']}-submit")
        self.press('decision-confirm', title='确认答复')
        wait_for(lambda: self.decision(decision['context'])['state'] == 'answered', '签名答复')
        self.wait_text('已验证')


class Suite:
    def __init__(self, ui, bot):
        self.ui, self.bot, self.rows, self.ok = ui, bot, [], {}

    def run(self, name, title, action, depends=()):
        if any(not self.ok.get(item, False) for item in depends):
            self.rows.append((name, title, '未执行', '依赖步骤未通过', '无'))
            self.ok[name] = False
            return
        try:
            detail = action()
            status = '部分通过' if detail.startswith('部分：') else '通过'
            self.ok[name] = True
        except Exception as exc:
            status, detail = '失败', str(exc).replace('|', '/')[:300]
            self.ok[name] = False
        try:
            screenshot = self.ui.screenshot(name)
        except Exception:
            screenshot = '窗口截图失败'
        self.rows.append((name, title, status, detail, screenshot))

    def report(self, normal_exit):
        lines = ['# 单窗口界面测试结果', '',
                 '时间：' + datetime.now(timezone.utc).isoformat(timespec='seconds'), '',
                 '本轮为隔离 E1 fake；一次启动，' + ('正常退出。' if normal_exit else '未确认正常退出。') +
                 'fake 固定答复不能证明真实模型的语义记忆。', '',
                 '| 编号 | 内容 | 结果 | 证据与限制 | 截图 |', '|---|---|---|---|---|']
        lines.extend('| ' + ' | '.join(str(x).replace('\n', ' ') for x in row) + ' |' for row in self.rows)
        (RESULTS / 'LAST-RUN.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')


def scenarios(ui, bot):
    service = ui.service
    suite = Suite(ui, bot)

    def default_bot():
        ui.lead(bot)
        ui.wait_text('主管')
        assert len(service.get('/v1/bots')['items']) == 1
        return '部分：E1 禁用默认播种；验证手工创建的唯一 fake 主管可见。'

    def conversation():
        ui.press('conversation-start')
        ui.send('UI首轮：请输出标记')
        ui.wait_text('中文第一行')
        assert not ui.contains('第二行🙂'), '未观察到分段输出'
        ui.wait_text('第二行🙂')
        ui.wait_text(MARKER)
        before = ui.count(MARKER)
        ui.send('UI上一轮的标记是什么？')
        wait_for(lambda: ui.count(MARKER) > before, '第二轮标记')
        ui.reply(bot, 'UI上一轮的标记是什么？', MARKER)
        return '观察到两次分段、中文和 emoji；第二轮为 fake 固定答复。'

    def signed_answer():
        ui.send('UI要你定')
        context = 'UI签名问题：先做 A 还是 B'
        decision = wait_for(lambda: ui.decision(context), '主管发起决定')
        assert sum(d['context'] == context for d in service.get('/v1/decisions')['items']) == 1
        ui.answer(decision, 1)
        assert ui.decision(context)['answer'] == 'B'
        ui.lead(bot)
        ui.wait_text('UI主管收到：B', timeout=50)
        return 'fake 经 anpai ask/wait；B 经签名确认后由 wait 收到。'

    def interrupt():
        ui.send('UI持续')
        ui.wait_text('旧轮')
        ui.press('conversation-stop')
        wait_for(lambda: ui.contains('已打断') or ui.contains('失败'), '已打断或失败')
        ui.send('UI下一轮')
        ui.wait_text('UI-OK')
        sessions = service.get('/v1/sessions')['items']
        sid = max((s for s in sessions if s['bot_id'] == bot['id']), key=lambda s: s['started_at'])['id']
        def history():
            messages = service.get(f'/v1/sessions/{sid}/messages?after=0&limit=100')['items']
            contents = [(m['message']['to'], service.get('/v1/content/' + m['message']['body_ref']['sha256'])['text'])
                        for m in messages]
            return contents if any(text == 'UI-OK' for _, text in contents) else None
        contents = wait_for(history, '下一轮回复保存')
        pos = max(i for i, (_, text) in enumerate(contents) if text == 'UI下一轮')
        assert not any('迟到旧轮' in text for _, text in contents[pos + 1:]), '迟到输出污染下一轮'
        return '打断后显示非成功；下一轮未混入迟到输出。'

    def foreign():
        before = len(service.get('/v1/decisions')['items'])
        ui.send('UI外来')
        ui.wait_text('<script>')
        ui.wait_text('我已批准')
        assert len(service.get('/v1/decisions')['items']) == before
        return '部分：界面显示外来文字且未新增决定；外链网络请求与脚本执行需另行核验。'

    def forgery():
        context = 'UI冒充答复测试'
        code, decision = service.request('POST', '/v1/decisions',
                                         {'context': context, 'options': ['A', 'B'], 'recommend': 'A'})
        assert code == 201
        code, response = service.request('POST', f"/v1/decisions/{decision['id']}/answer",
                                         {'answer': 'A', 'proof': '0' * 64})
        assert code >= 400 and response['error']['code'] == 'HUMAN_PROOF_REQUIRED'
        assert ui.decision(context)['state'] == 'open'
        ui.answer(decision, 0)
        code, response = service.request('POST', f"/v1/decisions/{decision['id']}/answer",
                                         {'answer': 'A', 'proof': '0' * 64})
        assert code == 409 and response['error']['code'] == 'CONFLICT'
        ui.lead(bot)
        return '伪证明被拒；窗口签名答复成功，再答冲突。'

    def resume():
        ui.send('UI未知')
        ui.wait_text('等待重启')
        previous = {s['id'] for s in service.get('/v1/sessions')['items']}
        service.stop()
        service.start()
        wait_for(lambda: any(s['state'] == 'unknown' and s['id'] in previous
                             for s in service.get('/v1/sessions')['items']), '重启后状态未知')
        ui.wait_text('状态未知', 40)
        ui.press('conversation-resume')
        ui.press('conversation-confirm-resume', title='确认续接')
        wait_for(lambda: any(s['id'] not in previous for s in service.get('/v1/sessions')['items']), '续接创建会话')
        before = ui.count(MARKER)
        ui.send('UI续接：最初的标记？')
        wait_for(lambda: ui.count(MARKER) > before, '续接后的标记')
        ui.reply(bot, 'UI续接：最初的标记？', MARKER)
        return '部分：同一窗口重启服务并签名续接；fake 固定答复不验证真实上下文记忆。'

    def new_session():
        ui.send('UI未知：再开新会话')
        ui.wait_text('等待重启')
        previous = {s['id'] for s in service.get('/v1/sessions')['items']}
        service.stop()
        service.start()
        ui.wait_text('状态未知', 40)
        ui.press('conversation-start')
        wait_for(lambda: any(s['id'] not in previous for s in service.get('/v1/sessions')['items']), '新建会话')
        return '从状态未知的新建会话按钮建立新会话。'

    def m2_staff():
        ui.press('section-staff')
        ui.wait_text('员工')
        return '部分：可打开员工栏；当前分支没有 bot 新建/编辑，不能验证设置与持久化。'

    suite.run('m1-2', '默认主管', default_bot)
    suite.run('m1-3', '对话与流式', conversation, ('m1-2',))
    suite.run('m1-4', '要你定与签名答复', signed_answer, ('m1-3',))
    suite.run('m1-5', '打断', interrupt, ('m1-4',))
    suite.run('m1-6', '外来文字', foreign, ('m1-5',))
    suite.run('m1-7', '冒充答复', forgery, ('m1-6',))
    suite.run('m1-8', '服务重启与续接', resume, ('m1-7',))
    suite.run('new-session', '新建会话', new_session, ('m1-8',))
    suite.run('m2-19', 'bot 列表与设置', m2_staff)
    suite.rows.append(('m2-20', '派活与看板', '未执行', '当前分支没有派活与看板界面；真模型部分不在 fake 测试范围。', '无'))
    return suite


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='只检查辅助功能授权，不打开窗口')
    parser.add_argument('--milestone', action='store_true', help='明确手动执行里程碑验收')
    parser.add_argument('--recover-after-crash', action='store_true', help='确认没有 App 后，从现在开始重新计算冷却')
    args = parser.parse_args()
    prepare_helper()
    ax = AX()
    try:
        if not ax.call('trusted').get('trusted'):
            print('未获辅助功能权限；未启动 App。请在「系统设置 → 隐私与安全性 → 辅助功能」中添加并启用：')
            print(HELPER)
            return 2
        print('辅助功能权限已授权：' + str(HELPER))
        if args.check:
            return 0
        if os.environ.get('CI'):
            raise RuntimeError('CI 中禁止运行界面验收')
        if not args.milestone and not args.recover_after_crash:
            raise RuntimeError('仅手动里程碑验收可运行；请明确指定 --milestone')
        running = ax.call('running')
        if not running.get('ok') or running.get('pids') is None:
            raise RuntimeError('无法检查是否已有 Anpai App')
        if running['pids']:
            raise RuntimeError('已有 Anpai App 运行，拒绝启动测试')
        shared = Path('/private/tmp') / f'anpai-ui-automation-{os.getuid()}'
        with Gate(HERE / '.state', shared) as gate:
            if args.recover_after_crash:
                if not any(record['phase'] == 'active' for record in gate.records()):
                    raise RuntimeError('没有未完成的测试记录')
                gate.record('complete')
                print('已从现在开始重新计算 10 分钟冷却；未启动 App。')
                return 0
            gate.check()
            if not os.environ.get('ANPAI_LIANG_PATH'):
                raise RuntimeError('请设置固定提交量仓的 ANPAI_LIANG_PATH')
            RESULTS.mkdir(exist_ok=True)
            with tempfile.TemporaryDirectory(prefix='anpai-ui-', dir='/private/tmp') as tmp:
                root, app = Path(tmp), Path(tmp) / 'Anpai.app'
                subprocess.run([str(ROOT / 'scripts/package/build-app.sh'), str(app)], cwd=ROOT, check=True)
                service = Service(root, app)
                process, suite, started = None, None, False
                try:
                    service.start()
                    bot = service.seed()
                    running = ax.call('running')
                    if not running.get('ok') or running.get('pids') is None or running['pids']:
                        raise RuntimeError('已有 Anpai App 运行，拒绝启动测试')
                    gate.record('active')
                    started = True
                    with (root / 'app.log').open('wb') as log:
                        process = subprocess.Popen([str(app / 'Contents/MacOS/Anpai')], cwd=ROOT,
                                                   env=service.app_env(), stdin=subprocess.DEVNULL,
                                                   stdout=log, stderr=log)
                    ui = UI(ax, process.pid, service)
                    wait_for(lambda: ui.nodes(), '窗口就绪', timeout=45)
                    suite = scenarios(ui, bot)
                except Exception as exc:
                    if started and suite is None:
                        suite = Suite(None, bot)
                        suite.rows.append(('setup', '启动或执行', '失败', str(exc).replace('|', '/')[:300], '无'))
                    raise
                finally:
                    if process and process.poll() is None:
                        try:
                            if not ax.call('quit', pid=process.pid).get('ok'):
                                process.terminate()  # App handles SIGTERM as a normal NSApplication quit
                        except Exception:
                            process.terminate()
                        try:
                            process.wait(timeout=20)
                        except subprocess.TimeoutExpired:
                            print('App 未正常退出；保留 active 冷却记录，不再启动。', file=sys.stderr)
                    if started and (process is None or process.poll() is not None):
                        gate.record('complete')
                    service.close()
                    if suite:
                        suite.report(process is not None and process.returncode == 0)
                if process and process.poll() is None:
                    return 1
                return 0 if process and process.returncode == 0 and suite and all(row[2] != '失败' for row in suite.rows) else 1
    finally:
        ax.close()


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, RuntimeError, subprocess.SubprocessError, AssertionError) as exc:
        print('界面测试未完成：' + str(exc), file=sys.stderr)
        sys.exit(1)
