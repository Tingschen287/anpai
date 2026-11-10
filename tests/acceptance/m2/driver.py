"""M2 headless driver. Reuses the M1 fixture and never starts an App window.

ps and lsof are pinned to LC_ALL=C so lstart stays five English fields.
"""
import importlib.util
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
M1 = HERE.parent / 'm1'
ROOT = HERE.parents[2]

_spec = importlib.util.spec_from_file_location('anpai_m1_driver', M1 / 'driver.py')
m1 = importlib.util.module_from_spec(_spec)
sys.modules['anpai_m1_driver'] = m1
_spec.loader.exec_module(m1)

_LOCALE = {'ps', 'lsof'}
_run, _popen = m1.subprocess.run, m1.subprocess.Popen


def _argv0(argv):
    if isinstance(argv, (list, tuple)) and argv:
        return os.path.basename(str(argv[0]))
    return ''


def _with_c(env):
    return {**(os.environ if env is None else env), 'LC_ALL': 'C'}


def _run_c(argv, *args, **kwargs):
    if _argv0(argv) in _LOCALE:
        kwargs['env'] = _with_c(kwargs.get('env'))
    return _run(argv, *args, **kwargs)


m1.subprocess.run = _run_c


def configure(root, point):
    """Isolated data dir, fake connector config, and this driver as the control process."""
    calls = os.environ.get('ANPAI_M2_CALLS', str(Path(root) / 'calls.jsonl'))
    cfg = m1.configure(root, point, calls)
    root = Path(root)
    for name in ('a', 'b', 'c', 'd'):
        (root / 'workspace/m2' / name).mkdir(parents=True, exist_ok=True)
    (root / 'workspace/m2/brief.md').write_text('M2 acceptance fixture\n', encoding='utf-8')
    cfg.update(studio='m2/a', brief='m2/brief.md',
               control_argv=[sys.executable, '-B', str(HERE / 'driver.py'), str(root / 'config.json')])
    m1.dump(root / 'config.json', cfg)
    m1.dump(root / 'test-config.json', {
        'fake': {
            'scripts': [
                {'match': 'M2_STREAM|持续', 'steps': [{'stream': 'M2 {n}\n', 'interval': 0.05}]},
                {'match': 'M2_WAIT', 'steps': [{'wait': True}]},
                {'match': 'M2_IDLE', 'steps': [{'text': 'idle\n', 'split': 2}, {'result': 'success'}]},
                {'match': 'M2_STUCK', 'steps': [{'stream': 'stuck {n}\n', 'interval': 0.05}],
                 'on_interrupt': [{'sleep': 30}]},
            ],
            'default': {'steps': [
                {'run': [sys.executable, '-c',
                         'import secrets, pathlib; pathlib.Path("m2-effect.txt").write_text(secrets.token_hex(8)+"\\n")']},
                {'text': 'fake reply\n', 'split': 3}, {'result': 'success'}]},
            'turn_timeout': 30, 'cancel_timeout': 3},
        'recovery_interval': 0.1})
    return cfg


def main():
    m1.main()


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print(json.dumps({'error': str(exc)}, ensure_ascii=False))
        raise SystemExit(1)
