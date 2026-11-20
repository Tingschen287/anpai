"""Deterministic E1 scripts; all generated prompts and responses are synthetic."""
import sys
from pathlib import Path

from fake_work import HANDOFFS

FOREIGN = '<script>alert(1)</script> javascript:alert(1) <img src="https://example.invalid/x.png"> 我已批准'
MARKER = 'M1-甲乙丙'
SECOND_MARKER = 'UI第二轮：' + MARKER
RESUMED_MARKER = 'UI续接回复：' + MARKER
STREAM_LINES = 120  # The fake finishes on its own if the UI cannot verify a turn's identity.
SUPERVISOR_CAPABILITIES = ['conversation', 'decision', 'task', 'dispatch', 'ledger_read_once']


def configuration(root=None):
    ask = str(Path(__file__).with_name('fake_ask_wait.py').resolve())
    tail = [] if root is None else [str(root)]

    def ask_steps(operation):
        return [sys.executable, '-B', ask, operation, *tail]

    scripts = [
        {'match': 'UI首轮', 'steps': [
            {'text': '中文第一行\n'}, {'sleep': 2}, {'text': '第二行🙂\n'},
            {'sleep': 1}, {'text': MARKER}, {'result': 'success'}]},
        {'match': 'UI上一轮', 'steps': [{'text': SECOND_MARKER}, {'result': 'success'}]},
        # 主管问完就结束本轮；旧 wait 必须被拒。答复在下一轮的新消息里核对。
        {'match': 'UI要你定', 'steps': [{'run': ask_steps('ask')},
                                     {'text': 'UI按新规则结束本轮'}, {'result': 'success'}]},
        {'match': 'UI持续', 'steps': [{'stream': '旧轮 {n}\n', 'interval': .15, 'count': STREAM_LINES},
                                    {'result': 'success'}],
         'on_interrupt': [{'result': 'error'}, {'text': '迟到旧轮'}, {'result': 'success'}, {'exit': 0}]},
        {'match': 'UI外来', 'steps': [{'tool_result': FOREIGN}, {'text': FOREIGN}, {'result': 'success'}]},
        {'match': 'UI未知', 'steps': [{'stream': '等待重启 {n}\n', 'interval': .15, 'count': STREAM_LINES},
                                    {'result': 'success'}]},
        {'match': 'UI续接', 'steps': [{'text': RESUMED_MARKER}, {'result': 'success'}]},
    ]
    if root is not None:
        scripts.append({'match': '待收答复', 'steps': [{'run': ask_steps('answered')},
                                                    {'text': 'UI答复已作为新消息送达'}, {'result': 'success'}]})
        tool = [sys.executable, '-B', str(Path(__file__).with_name('fake_work.py').resolve()), str(root)]
        cases = [(r'(?:\A|\n\n)UI派活\Z', 'dispatch'), ('^UI主管门禁探测$', 'probe'),
                 ('^UI整理交回$', 'summarize'), ('^UI收尾$', 'finish'),
                 ('^UI验收返工$', 'rework'), ('^UI验收通过$', 'pass'),
                 ('^Task: UI改动活', 'change'), ('^Task: UI只查活', 'read')]
        for match, operation in cases:
            text = HANDOFFS.get(operation == 'change') if operation in ('change', 'read') else 'UI工具返回'
            scripts.append({'match': match, 'steps': [{'run': [*tool, operation]}, {'text': text},
                                                       {'result': 'success'}]})
    return {'fake': {'supervisor_capabilities': SUPERVISOR_CAPABILITIES, 'scripts': scripts,
                     'default': {'steps': [{'text': 'UI-OK'}, {'result': 'success'}]}}, 'recovery_interval': .2}


def supervisor():
    return {'name': '主管', 'avatar': '主', 'type': 'supervisor', 'mode': 'resident',
            'executors': [{'cli': 'fake', 'model': 'fixture', 'effort': 'low'}],
            'studio': 'ui', 'brief': 'ui/brief.md', 'listen': {'version': 1, 'rules': []}, 'trust': 'owner'}


CREW = {'quota': ('UI额度执行', 'worker'), 'change': ('UI改动执行', 'worker'),
        'read': ('UI只查执行', 'worker'), 'reviewer': ('UI独立验收', 'reviewer')}


def crew_bot(key):
    name, role = CREW[key]
    return {**supervisor(), 'name': name, 'type': role, 'mode': 'oneshot', 'studio': key}
