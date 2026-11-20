"""E1 tools invoked by fake bots with the service-injected session identity."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import traceback

# Reuse the CLI's loopback endpoint and private token handling for calls without a CLI command.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

class ToolError(RuntimeError):
    pass


TITLES = {True: 'UI改动活', False: 'UI只查活'}
ARTIFACT = 'ui-change.txt'
HANDOFFS = {True: 'UI改动交回标记', False: 'UI只查交回标记'}
NOTES = {'rework': 'UI验收返工标记', 'pass': 'UI验收通过标记'}


def api(method, path, body=None, *, version=None, key=None, session=True):
    from core.cli.command import base_endpoint, exchange, load_token, token_path

    host, port = base_endpoint(None)
    token = load_token(token_path(None))
    # exchange supplies the authenticated bot identity. Task updates also require If-Match.
    if version is None:
        status, result = exchange(host, port, method, path, token, os.environ['ANPAI_SESSION'] if session else None, 5, body, key)
    else:
        from http.client import HTTPConnection
        connection = HTTPConnection(host, port, timeout=5)
        try:
            connection.request(method, path, json.dumps(body), {
                'Authorization': 'Bearer ' + token, 'X-Anpai-Session': os.environ['ANPAI_SESSION'],
                'Idempotency-Key': key, 'If-Match': f'"{version}"', 'Content-Type': 'application/json',
            })
            response = connection.getresponse()
            status, result = response.status, json.loads(response.read())
        finally:
            connection.close()
    if not 200 <= status < 300:
        raise ToolError(f'{method} HTTP {status}')
    return result


def cli(*args, key, body):
    result = subprocess.run(['anpai', *args, '--idempotency-key', key], input=json.dumps(body),
                            capture_output=True, text=True, timeout=10)
    if result.returncode:
        raise ToolError('anpai ' + args[0] + ' failed')
    return json.loads(result.stdout)


def move(task, state, **fields):
    return api('PATCH', '/v1/tasks/' + task['id'], {'state': state, **fields}, version=task['revision'],
               key=f"ui-{task['id']}-{state}")


def dispatch(crew):
    for change, title in TITLES.items():
        task = cli('task', 'create', key=f'ui-task-{change}',
                   body={'owner_bot': crew['lead'], 'title': title, 'change': change})
        task = move(task, 'running')
        worker = crew['change' if change else 'read']
        cli('dispatch', task['id'], key=f'ui-dispatch-{change}', body={
            'executor': worker['bot_id'], 'session_id': worker['id'], 'bot_version': worker['bot_version'],
            'model': 'fixture', 'effort': 'low', 'task_revision': task['revision'],
        })


def work(root, change):
    deadline = time.monotonic() + 42
    while not (root / 'release').exists():
        if time.monotonic() >= deadline:
            raise RuntimeError('running board was not released')
        time.sleep(.1)
    if change:
        (root / 'workspace/change' / ARTIFACT).write_text(HANDOFFS[True] + '\n')


def task_for(change):
    return next(item for item in api('GET', '/v1/tasks')['items'] if item['title'] == TITLES[change])


def summarize():
    changed = task_for(True)
    runs = api('GET', f"/v1/tasks/{changed['id']}/runs")['items']
    run = next(run for run in runs if run['status'] == 'done')
    messages = api('GET', f"/v1/sessions/{run['session_id']}/messages", session=False)['items']
    handoff = next(row['message']['body_ref'] for row in messages
                   if row.get('turn_id') == run['id'] and row['message']['kind'] == 'handoff')
    move(changed, 'waiting', evidence=[handoff])
    move(task_for(False), 'waiting')


def review(root, verdict):
    notes = json.loads((root / 'crew.json').read_text())['notes']
    for change in ((True, False) if verdict == 'pass' else (True,)):
        task = task_for(change)
        cli('review', task['id'], key=f'ui-review-{verdict}-{change}',
            body={'revision': task['revision'], 'verdict': verdict, 'notes_ref': notes[verdict]})


def main(root, operation):
    if operation == 'dispatch':
        dispatch(json.loads((root / 'crew.json').read_text()))
    elif operation in ('change', 'read'):
        work(root, operation == 'change')
    elif operation == 'summarize':
        summarize()
    elif operation in NOTES:
        review(root, operation)
    elif operation == 'finish':
        for change in (True, False):
            move(task_for(change), 'done')
    print('UI工具完成')


if __name__ == '__main__':
    root, operation = Path(sys.argv[1]), sys.argv[2]
    try:
        main(root, operation)
    except Exception as exc:
        frame = traceback.extract_tb(exc.__traceback__)[-1]
        detail = str(exc) if isinstance(exc, ToolError) else type(exc).__name__
        with (root / 'fake-tools.log').open('a') as log:
            log.write(f'{operation}: {frame.name}:{frame.lineno} {detail}\n')
        sys.exit(1)
