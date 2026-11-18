"""Point 18 through the ordinary headless service and the existing CLI fixtures."""
import ast
from contextlib import contextmanager
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote, urlsplit

from support import API, ROOT, check, uid

sys.path.insert(0, str(ROOT))
from scripts.checks.status_probe import _ready, _stop, _token

SPECS = {
    'acp': ('kimi', 'kimi-code/kimi-for-coding', 'default'),
    'codex': ('codex', 'gpt-6-luna', 'low'),
    'grok': ('grok', 'grok-4.7', 'default'),
}
FAKE_TESTS = ROOT / 'tests/core/connectors'


def _write_cli(path, code):
    path.write_text('#!/usr/bin/env python3\n' + code, encoding='utf-8')
    path.chmod(0o700)


def _fake_cli(destination, family):
    test = FAKE_TESTS / f'test_{family}.py'
    source = test.read_text(encoding='utf-8')
    if family == 'codex':
        source = source.replace('json.loads(sys.stdin.read() or "{}")', 'request_body(sys.stdin.read())')
        source = 'os.environ["ANPAI_CODEX_FAKE"] = "1"\n' + source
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
    _write_cli(destination, '''import json
import os
assert os.environ.get("ANPAI_SESSION") and os.environ.get("ANPAI_BASE_URL")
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
with open(BUDGET, "a+", encoding="ascii") as ledger:
    fcntl.flock(ledger, fcntl.LOCK_EX)
    ledger.seek(0)
    if len(ledger.readlines()) >= 6:
        raise SystemExit(78)
    ledger.write("start\\n")
    ledger.flush()
    os.fsync(ledger.fileno())
os.execv(EXECUTABLE, [EXECUTABLE, *sys.argv[1:]])
'''.replace('BUDGET', repr(str(budget))).replace('EXECUTABLE', repr(executable)))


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
        records = [Path.home() / '.grok/sessions' / quote(str(cwd), safe='') / native / 'chat_history.jsonl']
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
def _service(case, env, root, bin_dir):
    data = root / 'data'
    work = root / 'work'
    work.mkdir()
    env['LC_ALL'] = 'C'
    env['PATH'] = os.pathsep.join((str(bin_dir), str(Path(sys.executable).parent), env.get('PATH', os.defpath)))
    with subprocess.Popen([sys.executable, '-B', '-m', 'core.api', '--data-dir', str(data),
                           '--workspace', str(work), '--port', '0'], cwd=ROOT, env=env,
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
    # Check the existing schema and the optional availability extension independently.
    conn = http.client.HTTPConnection('127.0.0.1', urlsplit(case.base).port, timeout=5)
    try:
        conn.request('GET', '/v1/connectors', headers={'Authorization': 'Bearer ' + case.token})
        response = conn.getresponse()
        case.assertEqual(response.status, 200)
        listing = json.load(response)
    finally:
        conn.close()
    schema = API['paths']['/v1/connectors']['get']['responses']['200']['content']['application/json']['schema']
    check(schema, {**listing, 'items': [{k: v for k, v in item.items() if k != 'unavailable_reason'}
                                       for item in listing['items']]})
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
    case.assertEqual(len(entries), 1)
    message = entries[0]
    case.assertEqual((message['thread'], message['from'], message['to']),
                     (thread, session['bot_id'], recipient))
    return case.http('GET', '/v1/content/' + message['body_ref']['sha256'])['text']


def _exercise(case, family, work, real):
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
    case.assertEqual(first['status'], 'done', 'dispatch did not settle successfully')
    first_text = _handoff(case, session, run['id'], task['id'], owner)
    case.assertTrue((marker if real else '中文') in first_text, 'dispatch handoff lacks expected response')

    def native():
        return next(s['cli_session_id'] for s in case.http('GET', '/v1/sessions?bot=' + bot['id'])['items']
                    if s['id'] == sid)

    first_native = native()
    case.assertTrue(first_native)
    prompt = ('Synthetic QA. Use one read-only tool to read only ./fixture.txt. '
              'After the tool succeeds, reply with the exact remembered marker from the previous turn '
              'and the exact file contents. Do not use the network or change files.')
    lease = case.lease(session)
    receipt, _ = case.send(session, lease, prompt if real else json.dumps({'mode': 'recall', 'recall': True}))
    second = receipt['turn']['id']
    end = case.wait(lambda: (item if (item := case.turn(session, receipt))['state']
                            not in ('running', 'cancel_pending') else None), 'normal connector follow-up')
    case.assertEqual(end['state'], 'succeeded')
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
    if real:
        case.assertTrue(file_marker in second_text, 'follow-up handoff lacks its file marker')
    return first_native, events


def run_connectors(case, real):
    case.timeout = 90 if real else 20
    with tempfile.TemporaryDirectory(prefix='anpai-r1-', dir='/private/tmp' if sys.platform == 'darwin' else None) as tmp:
        root = Path(tmp)
        bin_dir = root / 'bin'
        bin_dir.mkdir()
        env = {'PATH': os.defpath, 'HOME': tmp}
        budgets, versions = {}, {}
        if real:
            env = {k: v for k, v in os.environ.items() if not k.startswith('ANPAI_')}
            budget_root = Path(os.environ['ANPAI_M2_CALL_DIR']).resolve(strict=True)
            for family in real:
                binary = SPECS[family][0]
                executable = shutil.which(binary) or shutil.which(str(Path.home() / {
                    'acp': '.kimi-code/bin', 'codex': '.local/bin', 'grok': '.grok/bin'}[family] / binary))
                if not executable:
                    continue
                versions[family] = subprocess.check_output([executable, '--version'], env=env,
                                                            text=True, stderr=subprocess.DEVNULL, timeout=10).strip()
                budgets[family] = budget_root / (family + '.calls')
                _real_cli(bin_dir / binary, executable, budgets[family])
        else:
            _write_cli(bin_dir / 'claude', 'raise SystemExit("unexpected Claude launch")\n')
            for family, (binary, _, _) in SPECS.items():
                _fake_cli(bin_dir / binary, family)
        with _service(case, env, root, bin_dir) as work:
            found = _discover(case)
            for family in real or SPECS:
                with case.subTest(connector=family, real=bool(real)):
                    if real and (family not in budgets or _count(budgets[family]) > 4):
                        case.skipTest(f'环境: {family} CLI 不可用或本轮剩余额度不足两次')
                    case.assertNotIn('unavailable_reason', found[family])
                    caps = found[family]['capabilities']
                    case.assertEqual((caps['resume'], caps['stream_json'], caps['service_lease_required']),
                                     (True, True, True))
                    before = _count(budgets[family]) if real else 0
                    record = {'cli': family, 'version': versions.get(family), 'native_id': None, 'actual_models': []}
                    try:
                        native, events = _exercise(case, family, work, bool(real))
                        record['native_id'] = native
                        if real:
                            record['actual_models'] = _models(family, native, work / family, events)
                            case.assertTrue(record['actual_models'], '缺少原生会话的模型记录')
                            case.assertEqual(_count(budgets[family]) - before, 2)
                    finally:
                        if real:
                            record['calls'] = _count(budgets[family]) - before
                            print(json.dumps(record, ensure_ascii=False), flush=True)
