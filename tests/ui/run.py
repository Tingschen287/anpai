#!/usr/bin/env python3
"""Manual milestone test. A run owns exactly one App process and one normal quit."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

from evidence import app_log_summary, safe_bind
from fixture import MARKER, RESUMED_MARKER, SECOND_MARKER
from harness import AX, Gate, HELPER, HERE, ROOT, Service, prepare_helper, screen_lock_status
from milestones import MISSING_WORK, m2_staff, m2_work
from runtime import CheckFailed, RESULTS, Suite, Turn, UI, require, wait_for


def scenarios(ui, bot):
    service = ui.service
    suite = Suite(ui, service)

    def default_bot():
        ui.lead(bot)
        ui.wait_text('主管')
        require(len(service.get('/v1/bots')['items']) == 1, '应只有一位 fake 主管')
        return '部分：E1 禁用默认播种；验证手工创建的唯一 fake 主管可见。'

    def conversation():
        ui.ready(bot)
        ui.send('UI首轮：请输出标记')
        def first_chunk():
            first, second = ui.matches('中文第一行', '第二行🙂')
            if first:
                require(not second, '未观察到分段输出')
                return True
            return False

        wait_for(first_chunk, '第一段流式文本')
        ui.wait_text('第二行🙂')
        ui.wait_text(MARKER)
        turn = ui.send('UI上一轮的标记是什么？')
        ui.wait_text(SECOND_MARKER, label='第二轮标记')
        ui.reply(turn, SECOND_MARKER)
        return '观察到两次分段、中文和 emoji；第二轮为 fake 固定答复。'

    def signed_answer():
        ui.ready(bot)
        cursor = service.get('/v1/snapshot')
        turn = ui.send('UI要你定')
        context = 'UI签名问题：先做 A 还是 B'
        decision = wait_for(lambda: ui.decision(context), '主管发起决定')
        require(sum(d['context'] == context for d in service.get('/v1/decisions')['items']) == 1, '决定应只创建一次')
        # 主管问完就结束本轮：不阻塞等待，界面能看到本轮工具回执。
        wait_for(lambda: ui.turn_state(turn) == 'succeeded', '提问轮先结束')
        ui.tool_receipt(turn, cursor, 'UI提问已发出，按新规则结束本轮',
                        label='提问轮工具事件包含成功回执')
        require(ui.decision(context)['state'] == 'open', '提问后决定应仍为 open')
        delivery_cursor = service.get('/v1/snapshot')
        ui.answer(decision, 1)
        answered = ui.decision(context)
        require(answered['answer'] == 'B' and answered.get('answered_via') == 'mac_signed' and answered.get('answered_by'), '保存 B 与签名来源')

        def delivery():
            for row in ui.messages(turn.session_id):
                if row.get('turn_id') and row['turn_id'] != turn.id:
                    text = ui.content(row['message']['body_ref'])
                    if '待收答复' in text and '签答：B' in text:
                        return Turn(bot['id'], turn.session_id, row['turn_id'])

        # The answer was given on the decisions page; go back to the supervisor's own
        # conversation before waiting for the message the answer comes back as.
        ui.press('section-conversation')
        ui.lead(bot)
        wait_for(lambda: ui.element('conversation-input') is not None, '回到原主管对话', 8)
        delivered = wait_for(delivery, '答复作为新消息送达原对话')
        wait_for(lambda: ui.turn_state(delivered) == 'succeeded', '回送轮结束')
        ui.tool_receipt(delivered, delivery_cursor, 'UI主管收到：B',
                        label='回送轮工具事件包含成功回执')
        ui.wait_text('待收答复', label='界面显示回送消息')
        return '主管发问后本轮即结束；B 经签名确认后作为新消息在下一轮送达。'

    def interrupt():
        ui.ready(bot)
        turn = ui.send('UI持续')
        ui.wait_text('旧轮')
        ui.stop_turn(turn)
        wait_for(lambda: ui.turn_state(turn) in ('interrupted', 'failed'),
                 '旧轮打断后以非成功结清')
        wait_for(lambda: ui.contains('已停止') or ui.contains('出错了'), '界面显示已停止或失败')
        ui.send('UI下一轮')
        ui.wait_text('UI-OK')
        def history():
            messages = ui.messages(turn.session_id)
            contents = [(m['message']['to'], ui.content(m['message']['body_ref']))
                        for m in messages]
            outgoing = [i for i, (_, text) in enumerate(contents) if text == 'UI下一轮']
            return contents if outgoing and any(text == 'UI-OK' for _, text in contents[outgoing[-1] + 1:]) else None
        contents = wait_for(history, '下一轮回复保存')
        pos = max(i for i, (_, text) in enumerate(contents) if text == 'UI下一轮')
        require(not any('迟到旧轮' in text for _, text in contents[pos + 1:]), '迟到输出污染下一轮')
        return '打断后显示非成功；下一轮未混入迟到输出。'

    def foreign():
        ui.ready(bot)
        before = len(service.get('/v1/decisions')['items'])
        ui.send('UI外来')
        ui.wait_text('<script>')
        ui.wait_text('我已批准')
        require(len(service.get('/v1/decisions')['items']) == before, '外来文字产生了决定')
        return '部分：界面显示外来文字且未新增决定；外链网络请求与脚本执行需另行核验。'

    def forgery():
        ui.ready(bot)
        context = 'UI冒充答复测试'
        code, decision = service.request('POST', '/v1/decisions',
                                         {'context': context, 'options': ['A', 'B'], 'recommend': 'A'})
        require(code == 201, '冒充测试的决定未建成')
        code, response = service.request('POST', f"/v1/decisions/{decision['id']}/answer",
                                         {'answer': 'A', 'proof': '0' * 64})
        require(code >= 400 and response['error']['code'] == 'HUMAN_PROOF_REQUIRED', '服务应拒绝伪证明')
        require(ui.decision(context)['state'] == 'open', '拒绝后决定应仍为 open')
        ui.answer(decision, 0)
        code, response = service.request('POST', f"/v1/decisions/{decision['id']}/answer",
                                         {'answer': 'A', 'proof': '0' * 64})
        require(code == 409 and response['error']['code'] == 'CONFLICT', '签名后再答应冲突')
        ui.lead(bot)
        return '伪证明被拒；窗口签名答复成功，再答冲突。'

    def resume():
        ui.ready(bot)
        setup = ui.send('UI首轮：续接夹具')
        ui.reply(setup, MARKER)
        turn = ui.send('UI未知')
        ui.wait_text('等待重启')
        ui.restart_running_turn(turn)
        wait_for(lambda: any(s['state'] == 'unknown' and s['id'] == turn.session_id
                             for s in ui.bot_sessions(bot)), '重启后状态未知')
        ui.wait_text('上次对话中断，最后一轮可能没完成', 40)
        ui.open_session(bot, 'conversation-resume', resume_from=turn.session_id)
        resumed = ui.send('UI续接：最初的标记？')
        ui.wait_text(RESUMED_MARKER, label='续接后的标记')
        ui.reply(resumed, RESUMED_MARKER)
        return '部分：同一窗口重启服务并签名续接；fake 固定答复不验证真实上下文记忆。'

    def new_session():
        ui.ready(bot)
        turn = ui.send('UI未知：再开新会话')
        ui.wait_text('等待重启')
        ui.restart_running_turn(turn)
        wait_for(lambda: any(s['id'] == turn.session_id and s['state'] == 'unknown' for s in ui.bot_sessions(bot)),
                 '新建前旧会话在服务重启后状态未知')
        ui.wait_text('上次对话中断，最后一轮可能没完成', 40)
        ui.open_session(bot, 'conversation-start')
        return '从状态未知的新建会话按钮建立新会话。'

    suite.run('m1-2', default_bot)
    suite.run('m1-3', conversation)
    suite.run('m1-4', signed_answer)
    suite.run('m1-5', interrupt)
    suite.run('m1-6', foreign)
    suite.run('m1-7', forgery)
    suite.run('m1-8', resume)
    suite.run('new-session', new_session)
    suite.run('m2-19', lambda: m2_staff(ui))
    suite.run('m2-20', lambda: m2_work(ui, bot), limitations=MISSING_WORK)
    return suite


LOCKED_MESSAGE = '屏幕已锁定，界面验收不开跑；解锁后重试'
UNKNOWN_LOCK_MESSAGE = '无法判断屏幕锁定状态，界面验收不开跑；请检查 ioreg 后重试'
WORKSPACE_WIZARD_CANCEL = 'workspace-cancel'
WORKSPACE_WIZARD_CONFIRM = 'workspace-confirm'
WORKSPACE_WIZARD_ROW = (
    'startup-wizard',
    '首次工作空间向导',
    '已关闭',
    '窗口就绪后检测到「选择工作空间」向导，按一次「暂不设置」并确认弹层消失。',
    '无',
    '无',
)


def _enclosing_sheet(nodes, index):
    seen = set()
    current = index
    while type(current) is int and 0 <= current < len(nodes) and current not in seen:
        seen.add(current)
        if nodes[current].get('role') == 'AXSheet':
            return current
        current = nodes[current].get('parent')
    return None


def workspace_wizard_sheet(nodes):
    """Return the AXSheet index of the workspace wizard, or None if absent."""
    ids_by_sheet = {}
    for index, row in enumerate(nodes):
        sheet = _enclosing_sheet(nodes, index)
        if sheet is not None and isinstance(row.get('id'), str):
            ids_by_sheet.setdefault(sheet, set()).add(row['id'])
    for sheet, ids in ids_by_sheet.items():
        if WORKSPACE_WIZARD_CANCEL in ids and WORKSPACE_WIZARD_CONFIRM in ids:
            return sheet
    return None


def dismiss_workspace_wizard(ui, *, shell_timeout=30, settle=2.0, close_timeout=10, poll=0.15):
    """Dismiss the first-run workspace wizard once if it appears after window ready.

    Returns True when the wizard appeared and was closed, False when it did not appear.
    """
    def shell_or_wizard():
        nodes = ui.nodes()
        if not nodes:
            return None
        if workspace_wizard_sheet(nodes) is not None:
            return 'wizard'
        if any(row.get('id') == 'section-conversation' for row in nodes):
            return 'shell'
        return None

    state = wait_for(shell_or_wizard, '主界面或首次向导就绪', timeout=shell_timeout)
    if state == 'shell' and settle > 0:
        # ShellView calls presentIfNeeded() in .task right after mounting; wait briefly for the sheet.
        deadline = time.monotonic() + settle
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(poll, remaining))
            if workspace_wizard_sheet(ui.nodes()) is not None:
                state = 'wizard'
                break
    if state != 'wizard':
        return False

    def pressed_once():
        reply = ui.press_once(WORKSPACE_WIZARD_CANCEL)
        error = reply.get('error', '')
        if reply.get('ok') is True or error.startswith('AX_'):
            return reply
        if error == 'ELEMENT_UNAVAILABLE':
            return None
        raise CheckFailed('点击「暂不设置」失败')

    reply = wait_for(pressed_once, '点击「暂不设置」关闭工作空间向导', timeout=close_timeout)

    def wizard_gone():
        nodes = ui.nodes()
        if not nodes:
            return False
        return not any(
            row.get('role') == 'AXSheet'
            or row.get('id') in (WORKSPACE_WIZARD_CANCEL, WORKSPACE_WIZARD_CONFIRM)
            for row in nodes
        )

    gone_label = ('「选择工作空间」向导弹层消失' if reply.get('ok') is True
                  else '「暂不设置」点击回执异常，向导弹层未消失')
    wait_for(wizard_gone, gone_label, timeout=close_timeout)
    return True


def require_screen_unlocked():
    status = screen_lock_status()
    if status is True:
        raise RuntimeError(LOCKED_MESSAGE)
    if status is not False:
        raise RuntimeError(UNKNOWN_LOCK_MESSAGE)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='只检查辅助功能授权，不打开窗口')
    parser.add_argument('--milestone', action='store_true', help='明确手动执行里程碑验收')
    parser.add_argument('--recover-after-crash', action='store_true', help='确认没有 App 后，从现在开始重新计算冷却')
    args = parser.parse_args()
    lock_status = screen_lock_status()
    print('屏幕未锁定' if lock_status is False else
          LOCKED_MESSAGE if lock_status is True else UNKNOWN_LOCK_MESSAGE)
    if not args.check and lock_status is not False:
        return 1
    prepare_helper()
    ax = AX()
    try:
        if not ax.call('trusted').get('trusted'):
            print('未获辅助功能权限；未启动 App。请在「系统设置 → 隐私与安全性 → 辅助功能」中添加并启用：')
            print(HELPER)
            return 2
        print('辅助功能权限已授权：' + str(HELPER))
        if args.check:
            return 0 if lock_status is False else 1
        if os.environ.get('CI'):
            raise RuntimeError('CI 中禁止运行界面验收')
        if not args.milestone and not args.recover_after_crash:
            raise RuntimeError('仅手动里程碑验收可运行；请明确指定 --milestone')
        running = ax.call('running')
        if not running.get('ok') or type(running.get('running')) is not bool:
            raise RuntimeError('无法检查是否已有 Anpai App')
        if running['running']:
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
                process, suite, started, binding_verified = None, None, False, False
                last_bind, bind_details = None, {}
                try:
                    service.start()
                    bot = service.seed()
                    running = ax.call('running')
                    if not running.get('ok') or running.get('running') is not False:
                        raise RuntimeError('已有 Anpai App 运行，拒绝启动测试')
                    require_screen_unlocked()
                    gate.record('active')
                    started = True
                    with (root / 'app.log').open('wb') as log:
                        process = subprocess.Popen([str(app / 'Contents/MacOS/Anpai')], cwd=ROOT,
                                                   env=service.app_env(), stdin=subprocess.DEVNULL,
                                                   stdout=log, stderr=log)
                    def bound():
                        nonlocal binding_verified, last_bind
                        last_bind = ax.call('bind', bundle=str(app))
                        if not last_bind.get('ok'):
                            return False
                        pid = last_bind.get('bound_pid')
                        require(type(pid) is int and pid == process.pid, '辅助程序绑定的进程与本轮启动进程不同')
                        binding_verified = True
                        return True

                    wait_for(bound, '辅助程序绑定本轮测试包与进程', 45)
                    ui = UI(ax, service, bot)
                    wait_for(lambda: ui.nodes(), '窗口就绪', timeout=45)
                    wizard_closed = dismiss_workspace_wizard(ui)
                    suite = scenarios(ui, bot)
                    if wizard_closed:
                        suite.rows.insert(0, WORKSPACE_WIZARD_ROW)
                except Exception as exc:
                    if started and suite is None:
                        if process is not None and not binding_verified:
                            bind_details = {'bind': safe_bind(last_bind), 'poll': process.poll()}
                        suite = Suite(None, service)
                        suite.rows.append(suite.failure('setup', '启动或执行', exc,
                                                        ax=ax if binding_verified else None))
                    raise
                finally:
                    if process and process.poll() is None:
                        try:
                            if not binding_verified or not ax.call('quit').get('ok'):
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
                        if suite.rows and suite.rows[0][0] == 'setup':
                            row = suite.rows[0]
                            details = {**bind_details, 'exit_code': process.returncode if process else None,
                                       'app_log': app_log_summary(root / 'app.log')}
                            suite.rows[0] = (*row[:3], row[3] + '；启动诊断 ' + json.dumps(details), *row[4:])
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
