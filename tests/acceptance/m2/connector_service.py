"""Point 18 through the ordinary headless service and the existing CLI fixtures."""
import ast
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from urllib.parse import quote

from support import ROOT, uid

sys.path.insert(0, str(ROOT))
from core.connectors._environment import child_environment
from scripts.checks.status_probe import _ready, _stop, _token

SPECS = {
    'acp': ('kimi', 'kimi-code/kimi-for-coding', 'default'),
    'codex': ('codex', 'gpt-6-luna', 'low'),
    'grok': ('grok', 'grok-4.7', 'default'),
}
FAKE_TESTS = ROOT / 'tests/core/connectors'
MAX_CALLS = 3
FAKE_PROXY = 'http://127.0.0.1:9'
FAKE_UNRELATED = ('UNRELATED_SETTING', 'UNRELATED_KEY', 'UNRELATED_TOKEN',
                  'UNRELATED_SECRET', 'UNRELATED_PASSWORD')
PROXY_NAMES = ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY',
               'http_proxy', 'https_proxy', 'all_proxy', 'no_proxy')


def _write_cli(path, code):
    path.write_text('#!/usr/bin/env python3\n' + code, encoding='utf-8')
    path.chmod(0o700)


def _fake_cli(destination, family):
    test = FAKE_TESTS / f'test_{family}.py'
    source = test.read_text(encoding='utf-8')
    if family == 'codex':
        source = source.replace('json.loads(sys.stdin.read() or "{}")', 'request_body(sys.stdin.read())')
    else:
        tree = ast.parse(source)
        fixture = next(line for line in tree.body if isinstance(line, ast.Assign)
                       and any(isinstance(t, ast.Name) and t.id == 'FAKE' for t in line.targets))
        source = ast.literal_eval(fixture.value)
        if family == 'acp':
            source = source.replace('json.loads(req["params"]["prompt"][0]["text"])',
                                    'request_body(req["params"]["prompt"][0]["text"])')
        else:
            source = source.replace('json.loads(Path(prompt_path).read_text(encoding="utf-8"))',
                                    'request_body(Path(prompt_path).read_text(encoding="utf-8"))')
    _write_cli(destination, f'''import json
import os
import sys
if sys.argv[1:] == ["--version"]:
    assert all(not k.startswith("ANPAI_") for k in os.environ)
    print("fixture-version")
    raise SystemExit(0)
assert os.environ.get("ANPAI_SESSION") and os.environ.get("ANPAI_BASE_URL")
assert "ANPAI_TOKEN_FILE" not in os.environ
assert os.environ.get("ANPAI_SESSION_AUTH") == "1" and os.environ.get("ANPAI_PYTHON")
assert all(os.environ.get(k) == {FAKE_PROXY!r} for k in {PROXY_NAMES!r})
assert not any(k in os.environ for k in {FAKE_UNRELATED!r})
''' + '''
# Existing connector fixtures log selected environment fields. Keep tokens out of their logs.
os.environ = {k: v for k, v in os.environ.items() if not k.startswith("ANPAI_")}
def request_body(text):
    if text.startswith("Task: "):
        return json.loads(text.splitlines()[0][6:])
    return json.loads(text)
''' + source)


def _real_cli(destination, executable, budget):
    _write_cli(destination, '''import fcntl
import os
import sys
if sys.argv[1:] == ["--version"]:
    os.execv(EXECUTABLE, [EXECUTABLE, "--version"])
with open(BUDGET, "a+", encoding="ascii") as ledger:
    fcntl.flock(ledger, fcntl.LOCK_EX)
    ledger.seek(0)
    if len(ledger.readlines()) >= MAX_CALLS:
        raise SystemExit(78)
    ledger.write("start\\n")
    ledger.flush()
    os.fsync(ledger.fileno())
os.execv(EXECUTABLE, [EXECUTABLE, *sys.argv[1:]])
'''.replace('MAX_CALLS', str(MAX_CALLS))
            .replace('BUDGET', repr(str(budget))).replace('EXECUTABLE', repr(executable)))


def _count(budget):
    return len(budget.read_text(encoding='ascii').splitlines()) if budget.exists() else 0


def _models(family, native, cwd, events):
    if family == 'acp':
        return sorted({e['payload']['model'] for e in events if e['kind'] == 'done'
                       and e['payload'].get('model')})
    if not re.fullmatch(r'[a-fA-F0-9-]{36}', native or ''):
        return []
    if family == 'codex':
        root = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex') / 'sessions'
        records = root.glob(f'*/*/*/rollout-*-{native}.jsonl')
    else:
        root = Path(os.environ.get('GROK_HOME') or Path.home() / '.grok')
        records = [root / 'sessions' / quote(str(cwd), safe='') / native / 'chat_history.jsonl']
    found = set()
    for path in records:
        if not path.is_file():
            continue
        with path.open(encoding='utf-8') as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if family == 'codex':
                    model = row.get('payload', {}).get('model') if row.get('type') == 'turn_context' else None
                else:
                    model = row.get('model_id')
                if isinstance(model, str) and re.fullmatch(r'[A-Za-z0-9_.:/-]{1,96}', model):
                    found.add(model)
    return sorted(found)


@contextmanager
def _service(case, env, root, bin_dir, *, real):
    data = root / 'data'
    work = root / 'work'
    work.mkdir()
    env['LC_ALL'] = 'C'
    env['PATH'] = os.pathsep.join((str(bin_dir), str(Path(sys.executable).parent), env.get('PATH', os.defpath)))
    argv = [sys.executable, '-B', '-m', 'core.api', '--data-dir', str(data),
            '--workspace', str(work), '--port', '0']
    if not real:
        argv += ['--claude-command', str(bin_dir / 'missing-claude')]
    with subprocess.Popen(argv, cwd=ROOT, env=env,
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          start_new_session=True) as proc:
        try:
            deadline = time.monotonic() + 15
            address = _ready(proc, deadline)
            case.assertIsNotNone(address, 'normal service failed to start')
            case.base = 'http://127.0.0.1:' + str(address['port'])
            case.token = _token(data / 'run/token', proc, deadline)
            case.assertTrue(case.token, 'isolated service did not publish its token')
            yield work
        finally:
            case.assertTrue(_stop(proc), 'normal service failed to stop')


def _discover(case):
    listing = case.http('GET', '/v1/connectors')
    items = {item['id']: item for item in listing['items']}
    case.assertEqual(set(items), {'claude-code', *SPECS})
    for item in items.values():
        if 'unavailable_reason' in item:
            case.assertTrue(isinstance(item['unavailable_reason'], str) and item['unavailable_reason'].strip())
            case.assertIsNone(item['capabilities']['stream_json'])
    return items


def _turn_events(case, snap, *turn_ids):
    after, result = snap['high_watermark'], []
    while after is not None:
        page = case.http('GET', f'/v1/stream/events?after={after}&limit=100&epoch={snap["epoch"]}')
        result.extend(item['data'] for item in page['items']
                      if item['type'] == 'session.turn_event' and item['data']['turn_id'] in turn_ids)
        after = page['next_after']
    return result


def _handoff(case, session, turn, thread, recipient):
    messages = case.http('GET', f'/v1/sessions/{session["id"]}/messages')['items']
    entries = [entry['message'] for entry in messages
               if entry.get('turn_id') == turn and entry['message']['kind'] == 'handoff']
    case.assertEqual(len(entries), 1, 'expected one handoff for the settled turn')
    message = entries[0]
    case.assertEqual((message['thread'], message['from'], message['to']),
                     (thread, session['bot_id'], recipient))
    return case.http('GET', '/v1/content/' + message['body_ref']['sha256'])['text']


def _assert_settled(case, actual, expected, phase, snapshot, turn):
    if actual != expected:
        events = _turn_events(case, snapshot, turn)
        # Use the public ledger's already-redacted error. Do not capture CLI stderr.
        errors = [{k: event['payload'][k] for k in ('code', 'reason', 'message', 'rpc_code')
                   if k in event['payload']} for event in events if event['kind'] == 'error']
        case.fail(f'{phase}: {actual}. {json.dumps(errors, ensure_ascii=False)}')


def _exercise(case, family, work, record=None):
    real = record is not None
    marker, file_marker = 'remember-' + uid(), 'file-' + uid()
    studio = work / family
    studio.mkdir()
    (studio / 'fixture.txt').write_text(file_marker + '\n', encoding='utf-8')
    _, model, effort = SPECS[family]
    specs = [{'cli': family, 'model': model if real else 'fixture', 'effort': effort}]
    owner = case.http('GET', '/v1/bots')['items'][0]['id']
    bot, _ = case.bot('worker', specs, studio=family)
    session = case.session(bot, family)
    sid = session['id']
    case.assertIsNone(session['cli_session_id'])
    title = (f'Synthetic QA. Remember {marker} for the next turn. Reply with that exact marker. '
             'Do not use tools or access other files.') if real else json.dumps({'remember': marker})
    task = case.http('POST', '/v1/tasks', {**case.task_body({'id': owner}, change=False), 'title': title}, 201)
    snap = case.http('GET', '/v1/snapshot')
    run = case.dispatch_run(task, bot, session)
    first = case.wait_run(run)

    def native():
        return next(s['cli_session_id'] for s in case.http('GET', '/v1/sessions?bot=' + bot['id'])['items']
                    if s['id'] == sid)

    first_native = native()
    if record is not None:
        record['native_id'] = first_native
        record['actual_models'] = _models(family, first_native, studio, _turn_events(case, snap, run['id']))
    _assert_settled(case, first['status'], 'done', 'dispatch', snap, run['id'])
    case.assertTrue(first_native)
    first_text = _handoff(case, session, run['id'], task['id'], owner)
    case.assertTrue((marker if real else '中文') in first_text, 'dispatch handoff lacks expected response')
    prompt = ('Synthetic QA. Use one read-only tool to read only ./fixture.txt. '
              'After the tool succeeds, reply with the exact remembered marker from the previous turn '
              'and the exact file contents. Do not use the network or change files.')
    lease = case.lease(session)
    receipt, _ = case.send(session, lease, prompt if real else json.dumps({'mode': 'recall', 'recall': True}))
    second = receipt['turn']['id']
    end = case.wait(lambda: (item if (item := case.turn(session, receipt))['state']
                            not in ('running', 'cancel_pending') else None), 'normal connector follow-up')
    _assert_settled(case, end['state'], 'succeeded', 'follow-up', snap, second)
    case.assertEqual(first_native, native())
    second_text = _handoff(case, session, second, sid, 'local')
    case.assertTrue(marker in second_text, 'follow-up handoff lacks its prior context marker')
    events = _turn_events(case, snap, run['id'], second)
    for turn in (run['id'], second):
        kinds = {e['kind'] for e in events if e['turn_id'] == turn and not e['late']}
        case.assertTrue({'done', 'usage'} <= kinds, kinds)
    tools = [e for e in events if e['turn_id'] == second and not e['late']]
    case.assertTrue(any(e['kind'] == 'tool_call' for e in tools))
    case.assertTrue(any(e['kind'] == 'tool_result' and not e['payload'].get('is_error')
                        and e['payload'].get('status') in (None, 'completed', 'success') for e in tools))
    if record is not None:
        record['actual_models'] = _models(family, first_native, studio, events)
        case.assertTrue(record['actual_models'], '缺少原生会话的模型记录')
        case.assertTrue(file_marker in second_text, 'follow-up handoff lacks its file marker')


def run_connectors(case, enabled=None):
    real = enabled is not None
    case.timeout = 90 if real else 20
    with tempfile.TemporaryDirectory(prefix='anpai-r1-', dir='/private/tmp' if sys.platform == 'darwin' else None) as tmp:
        root = Path(tmp)
        bin_dir = root / 'bin'
        bin_dir.mkdir()
        env = {'PATH': os.defpath, 'HOME': tmp}
        budgets, versions, unavailable = {}, {}, {}
        if enabled:
            env = {name: value for family in SPECS for name, value in child_environment(family).items()}
            budget_root = Path(os.environ['ANPAI_M2_CALL_DIR']).resolve(strict=True)
            for family in enabled:
                binary = SPECS[family][0]
                executable = shutil.which(binary) or shutil.which(str(Path.home() / {
                    'acp': '.kimi-code/bin', 'codex': '.local/bin', 'grok': '.grok/bin'}[family] / binary))
                if not executable:
                    unavailable[family] = f'{binary} CLI executable not found or not executable'
                    continue
                try:
                    versions[family] = subprocess.check_output(
                        [executable, '--version'], env=child_environment(family),
                        text=True, stderr=subprocess.DEVNULL, timeout=10).strip()
                except (OSError, subprocess.SubprocessError) as exc:
                    unavailable[family] = f'{binary} CLI --version: {exc}'
                    continue
                budgets[family] = budget_root / (family + '.calls')
                _real_cli(bin_dir / binary, executable, budgets[family])
        if not real:
            env.update(dict.fromkeys(PROXY_NAMES, FAKE_PROXY))
            env.update(dict.fromkeys(FAKE_UNRELATED, 'synthetic'))
            for family, (binary, _, _) in SPECS.items():
                _fake_cli(bin_dir / binary, family)
        elif not enabled:
            for family in SPECS:
                case.real_connectors[family] = {'status': 'SKIP', 'calls': 0, 'reason': '未启用'}
            case.skipTest('正常服务 fake ACP/Codex/Grok 均已执行。真 CLI 默认关闭。')

        with _service(case, env, root, bin_dir, real=real) as work:
            found = _discover(case)
            if not real:
                case.assertIn('unavailable_reason', found['claude-code'])
            for family in SPECS:
                with case.subTest(connector=family, real=real):
                    record, budget, before = None, None, 0
                    if real:
                        budget = budgets.get(family)
                        before = _count(budget) if budget else 0
                        record = case.real_connectors[family] = {
                            'status': 'SKIP', 'version': versions.get(family), 'native_id': None,
                            'actual_models': [], 'calls': 0,
                        }
                    try:
                        if real:
                            reason = (('未启用' if family not in enabled else None)
                                      or unavailable.get(family) or found[family].get('unavailable_reason'))
                            if not reason and MAX_CALLS - before < 2:
                                reason = '本轮剩余额度不足两次'
                            if reason:
                                record['reason'] = reason
                                case.skipTest(f'{family}: {reason}')
                        case.assertNotIn('unavailable_reason', found[family])
                        caps = found[family]['capabilities']
                        case.assertEqual((caps['resume'], caps['stream_json'], caps['service_lease_required']),
                                         (True, True, True))
                        _exercise(case, family, work, record)
                        if record is not None:
                            case.assertEqual(_count(budget) - before, 2)
                            record['status'] = 'PASS'
                    except unittest.SkipTest:
                        raise
                    except Exception as exc:
                        if record is not None:
                            record.update(status='FAIL', reason=str(exc)[:500])
                        raise
                    finally:
                        if budget:
                            record['calls'] = _count(budget) - before
