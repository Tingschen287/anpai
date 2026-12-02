"""Workspace initialize and mount receipts from the real action entry.

The entry stores each finished request as that action's content receipt.
A failed receipt contributes its error code as the status. A settings reload
reads the workspace through the check path and does not store one of these receipts.
"""
import json

from core.backend.sessions import load_text


def install(control):
    control.observers['workspace_requests'] = lambda _root: requests(control.backend)


def requests(backend):
    found = []
    after = 0
    while True:
        page = backend.store.list_action_invocations(after=after, limit=100)
        for item in page['items']:
            record = _record(backend, item)
            if record is not None:
                found.append(record)
        after = page['next_after']
        if after is None:
            return found


def _record(backend, item):
    target = item['target']
    if target.get('kind') != 'plugin' or target.get('plugin_id') != 'workspace':
        return None
    if item['action'] not in ('initialize', 'mount'):
        return None
    path = item['arguments'].get('path')
    if not isinstance(path, str):
        return None
    ref = item['output_ref']
    if not ref:
        return {'action': item['action'], 'path': path, 'status': item['status'], 'result': None}
    result = json.loads(load_text(backend, ref))
    if not isinstance(result, dict):
        return None
    return {'action': item['action'], 'path': path, 'status': _status(item['status'], result), 'result': result}


def _status(status, result):
    error = result.get('error')
    if status == 'failed' and isinstance(error, dict):
        code = error.get('code')
        if isinstance(code, str) and code:
            return code
    return status
