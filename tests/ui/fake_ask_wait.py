"""Called by E1's fake child, with its real session identity and isolated service env.

主管改造第一块起，主管不阻塞等待：本轮问完就结束，答复作为新消息在下一轮送达。
这里同时守住两条：ask 必须留下一条未答决定，旧 wait 必须立即被拒并给出迁移提示；
答复只在下一轮里核对，不在提问轮里等。
"""
import json
from pathlib import Path
import subprocess
import sys
import time

from fake_work import api

CONTEXT = 'UI签名问题：先做 A 还是 B'
OPTIONS = ('A', 'B')
CHOICE = 'B'
RECORD = 'ask-wait.json'


def cli(*args, timeout):
    return subprocess.run(['anpai', *args], capture_output=True, text=True, timeout=timeout)


def ask():
    done = cli('ask', '--context', CONTEXT, '--option', OPTIONS[0], '--option', OPTIONS[1],
               '--recommend', OPTIONS[0], timeout=10)
    if done.returncode:
        sys.exit('主管发问失败')
    decision = json.loads(done.stdout)
    if not isinstance(decision, dict) or not decision.get('id') or decision.get('state') != 'open':
        sys.exit('主管发问没有留下一条未答决定')
    return decision


def refused(decision_id):
    begin = time.monotonic()
    try:
        done = cli('wait', decision_id, '--timeout', '45', timeout=10)
    except subprocess.TimeoutExpired:
        sys.exit('主管的 wait 仍在阻塞等待')
    elapsed = time.monotonic() - begin
    text = done.stdout + done.stderr
    forbidden, ends_turn = 'FORBIDDEN' in text, '结束本轮' in text
    if done.returncode == 0:
        sys.exit('主管的 wait 仍拿到了答复')
    if elapsed >= 3:
        sys.exit('主管的 wait 被拒绝得太慢')
    if not (forbidden and ends_turn):
        sys.exit('wait 没有给出 FORBIDDEN 和结束本轮的提示')
    return {'returncode': done.returncode, 'seconds': round(elapsed, 3),
            'forbidden': forbidden, 'ends_turn': ends_turn}


def answered(root):
    saved = json.loads((root / RECORD).read_text())
    items = api('GET', '/v1/decisions')['items']
    decision = next((item for item in items if item['id'] == saved['id']), None)
    if not decision or decision.get('state') != 'answered' or decision.get('answer') != CHOICE:
        sys.exit('新消息轮没有看到已签答复')
    if decision.get('answered_via') != 'mac_signed' or not decision.get('answered_by'):
        sys.exit('答复不是来自窗口签名确认')
    print(f'UI主管收到：{decision["answer"]}')


def main(operation, root):
    if operation == 'ask':
        decision = ask()
        refused_wait = refused(decision['id'])
        if root is not None:
            (root / RECORD).write_text(json.dumps({
                'id': decision['id'], 'context': decision['context'], 'wait': refused_wait}))
        print('UI提问已发出，按新规则结束本轮')
        return
    if operation != 'answered' or root is None:
        sys.exit('未知的假工具用法')
    answered(root)


if __name__ == '__main__':
    main(sys.argv[1] if len(sys.argv) > 1 else 'ask',
         Path(sys.argv[2]) if len(sys.argv) > 2 else None)
