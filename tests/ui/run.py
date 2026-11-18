#!/usr/bin/env python3
"""Manual milestone test. A run owns exactly one App process and one normal quit."""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from fixture import MARKER
from harness import AX, Gate, HELPER, HERE, ROOT, Service, prepare_helper
from milestones import MISSING_STAFF, MISSING_WORK, m2_staff, m2_work
from runtime import RESULTS, Suite, UI, require, wait_for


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
            values = [text for row in ui.nodes() for text in ui.texts(row)]
            if any('中文第一行' in text for text in values):
                require(not any('第二行🙂' in text for text in values), '未观察到分段输出')
                return True
            return False

        wait_for(first_chunk, '第一段流式文本')
        ui.wait_text('第二行🙂')
        ui.wait_text(MARKER)
        before = ui.count(MARKER)
        ui.send('UI上一轮的标记是什么？')
        wait_for(lambda: ui.count(MARKER) > before, '第二轮标记')
        ui.reply(bot, 'UI上一轮的标记是什么？', MARKER)
        return '观察到两次分段、中文和 emoji；第二轮为 fake 固定答复。'

    def signed_answer():
        ui.ready(bot)
        ui.send('UI要你定')
        context = 'UI签名问题：先做 A 还是 B'
        decision = wait_for(lambda: ui.decision(context), '主管发起决定')
        require(sum(d['context'] == context for d in service.get('/v1/decisions')['items']) == 1, '决定应只创建一次')
        ui.answer(decision, 1)
        answered = ui.decision(context)
        require(answered['answer'] == 'B' and answered.get('answered_via') == 'mac_signed' and answered.get('answered_by'), '保存 B 与签名来源')
        ui.lead(bot)
        ui.wait_text('UI主管收到：B', timeout=50)
        return 'fake 经 anpai ask/wait；B 经签名确认后由 wait 收到。'

    def interrupt():
        ui.ready(bot)
        ui.send('UI持续')
        ui.wait_text('旧轮')
        sid = ui.latest(bot)['id']
        turn = next(row['turn_id'] for row in reversed(ui.messages(sid))
                    if row['message']['to'] == bot['id'] and ui.content(row['message']['body_ref']) == 'UI持续')
        ui.press('conversation-stop')
        wait_for(lambda: service.get(f'/v1/sessions/{sid}/turns/{turn}')['state'] in ('interrupted', 'failed'),
                 '旧轮打断后以非成功结清')
        wait_for(lambda: ui.contains('已打断') or ui.contains('失败'), '界面显示已打断或失败')
        ui.send('UI下一轮')
        ui.wait_text('UI-OK')
        def history():
            messages = ui.messages(sid)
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
        ui.send('UI首轮：续接夹具')
        ui.reply(bot, 'UI首轮：续接夹具', MARKER)
        ui.send('UI未知')
        ui.wait_text('等待重启')
        previous = {s['id'] for s in service.get('/v1/sessions')['items'] if s['bot_id'] == bot['id']}
        interrupted_session = ui.latest(bot)['id']
        service.stop()
        service.start()
        wait_for(lambda: any(s['state'] == 'unknown' and s['id'] == interrupted_session
                             for s in service.get('/v1/sessions')['items']), '重启后状态未知')
        ui.wait_text('状态未知', 40)
        ui.press('conversation-resume')
        ui.press('conversation-confirm-resume', title='确认续接')
        wait_for(lambda: any(s['bot_id'] == bot['id'] and s['id'] not in previous for s in service.get('/v1/sessions')['items']), '续接创建会话')
        before = ui.count(MARKER)
        ui.send('UI续接：最初的标记？')
        wait_for(lambda: ui.count(MARKER) > before, '续接后的标记')
        ui.reply(bot, 'UI续接：最初的标记？', MARKER)
        return '部分：同一窗口重启服务并签名续接；fake 固定答复不验证真实上下文记忆。'

    def new_session():
        ui.ready(bot)
        ui.send('UI未知：再开新会话')
        ui.wait_text('等待重启')
        previous = {s['id'] for s in service.get('/v1/sessions')['items'] if s['bot_id'] == bot['id']}
        interrupted_session = ui.latest(bot)['id']
        service.stop()
        service.start()
        wait_for(lambda: ui.latest(bot)['id'] == interrupted_session and ui.latest(bot)['state'] == 'unknown',
                 '新建前旧会话在服务重启后状态未知')
        ui.wait_text('状态未知', 40)
        ui.press('conversation-start')
        wait_for(lambda: any(s['bot_id'] == bot['id'] and s['id'] not in previous for s in service.get('/v1/sessions')['items']), '新建会话')
        return '从状态未知的新建会话按钮建立新会话。'

    suite.run('m1-2', default_bot)
    suite.run('m1-3', conversation)
    suite.run('m1-4', signed_answer)
    suite.run('m1-5', interrupt)
    suite.run('m1-6', foreign)
    suite.run('m1-7', forgery)
    suite.run('m1-8', resume)
    suite.run('new-session', new_session)
    suite.run('m2-19', lambda: m2_staff(ui), limitations=MISSING_STAFF)
    suite.run('m2-20', lambda: m2_work(ui, bot), limitations=MISSING_WORK)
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
                    ui = UI(ax, process.pid, service, bot)
                    wait_for(lambda: ui.nodes(), '窗口就绪', timeout=45)
                    suite = scenarios(ui, bot)
                except Exception as exc:
                    if started and suite is None:
                        suite = Suite(None, service)
                        suite.rows.append(suite.failure('setup', '启动或执行', exc, ax=ax,
                                                        pid=process.pid if process else None))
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
