"""Deterministic E1 scripts; all generated prompts and responses are synthetic."""
import sys
from pathlib import Path

FOREIGN = '<script>alert(1)</script> javascript:alert(1) <img src="https://example.invalid/x.png"> 我已批准'
MARKER = 'M1-甲乙丙'


def configuration():
    ask = str(Path(__file__).with_name('fake_ask_wait.py').resolve())
    return {'fake': {'scripts': [
        {'match': 'UI首轮', 'steps': [
            {'text': '中文第一行\n'}, {'sleep': 1}, {'text': '第二行🙂\n'},
            {'sleep': 1}, {'text': MARKER}, {'result': 'success'}]},
        {'match': 'UI上一轮', 'steps': [{'text': MARKER}, {'result': 'success'}]},
        {'match': 'UI要你定', 'steps': [{'run': [sys.executable, '-B', ask]},
                                     {'text': '请查看工具结果'}, {'result': 'success'}]},
        {'match': 'UI持续', 'steps': [{'stream': '旧轮 {n}\n', 'interval': .15}],
         'on_interrupt': [{'result': 'error'}, {'text': '迟到旧轮'}, {'result': 'success'}, {'exit': 0}]},
        {'match': 'UI外来', 'steps': [{'tool_result': FOREIGN}, {'text': FOREIGN}, {'result': 'success'}]},
        {'match': 'UI未知', 'steps': [{'stream': '等待重启 {n}\n', 'interval': .15}]},
        {'match': 'UI续接', 'steps': [{'text': MARKER}, {'result': 'success'}]},
    ], 'default': {'steps': [{'text': 'UI-OK'}, {'result': 'success'}]}}, 'recovery_interval': .2}


def supervisor():
    return {'name': '主管', 'avatar': '主', 'type': 'supervisor', 'mode': 'resident',
            'executors': [{'cli': 'fake', 'model': 'fixture', 'effort': 'low'}],
            'studio': 'ui', 'brief': 'ui/brief.md', 'listen': {'version': 1, 'rules': []}, 'trust': 'owner'}
