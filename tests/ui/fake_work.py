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


def api(method, path, body=None, *, version=None, key=None):
    from core.cli.command import base_endpoint, exchange, load_token, token_path

    host, port = base_endpoint(None)
    session = os.environ['ANPAI_SESSION']
    # Supervisors receive a session credential, not the service's window credential.
    token = session if os.environ.get('ANPAI_SESSION_AUTH') == '1' else load_token(token_path(None))
    # exchange supplies the authenticated bot identity. Task updates also require If-Match.
    if version is None:
        status, result = exchange(host, port, method, path, token, session, 5, body, key)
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


def summarize(root):
    # One ledger read per supervisor turn. The fixture passes the actual handoff
    # reference observed by the window after the worker has settled.
    tasks = {task['title']: task for task in api('GET', '/v1/tasks')['items']}
    handoff = json.loads((root / 'handoff.json').read_text())
    move(tasks[TITLES[True]], 'waiting', evidence=[handoff])
    move(tasks[TITLES[False]], 'waiting')


def probe(root):
    from core.cli.command import base_endpoint, exchange

    if os.environ.get('ANPAI_SESSION_AUTH') != '1' or 'ANPAI_TOKEN_FILE' in os.environ:
        raise ToolError('supervisor did not receive isolated session authentication')
    host, port = base_endpoint(None)
    session = os.environ['ANPAI_SESSION']

    def request(path, header):
        return exchange(host, port, 'GET', path, session, header, 5)[0]

    results = {'first_read': request('/v1/tasks', session),
               'second_read': request('/v1/tasks', session),
               'forbidden': request('/v1/sessions', session),
               'missing_session_header': request('/v1/status', None)}
    (root / 'supervisor-gate.json').write_text(json.dumps(results))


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
        summarize(root)
    elif operation == 'probe':
        probe(root)
    elif operation in NOTES:
        review(root, operation)
    elif operation == 'finish':
        tasks = {task['title']: task for task in api('GET', '/v1/tasks')['items']}
        for change in (True, False):
            move(tasks[TITLES[change]], 'done')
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
