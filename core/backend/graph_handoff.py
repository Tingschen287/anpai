"""Submit only the persisted successful Run's own Graph handoff."""
import hashlib
import json
import logging
import subprocess

from core.api import APIError
from core.store import StoreError

from . import graph_dispatch
from .events import rows
from .sessions import load_text

_LOG = logging.getLogger(__name__)
_CLAIM = ('@anpai-graph-handoff', 'INTERNAL', '/graph/handoff/run')


def handoff_id(backend, run_id):
    """Find the message actually persisted for this turn, never a supplied body."""
    found = rows(backend.store, """SELECT m.mid FROM messages m
        JOIN session_messages sm ON sm.mid=m.mid JOIN idempotency i ON i.key=m.mid
        JOIN runs r ON r.session_id=sm.session_id AND r.id=?
        WHERE m.kind='handoff' AND i.principal='@anpai-turns' AND i.method='INTERNAL'
          AND i.path='/messages/turn' AND json_extract(i.response,'$.turn_id')=r.id
        ORDER BY sm.seq""", run_id)
    return found[0]['mid'] if len(found) == 1 else None


def _recover_submission(backend, root, run, receipt, mid):
    if backend.dispatch_ledger.graph_submission(run['id']) is not None:
        return False
    node = graph_dispatch._controller(root, 'read-node', receipt['node'])['node']
    history = node['status_history']
    starts = [event for event in history if event['event_type'] == 'node_started'
              and event['event_id'] == receipt['event_id'] and event['attempt'] == receipt['attempt']
              and (event.get('actor') or {}).get('id') == run['executor']]
    digest = hashlib.sha256(mid.encode('utf-8', 'surrogatepass')).hexdigest()
    found = [event for event in history if event['event_type'] == 'node_submitted'
             and event['attempt'] == receipt['attempt'] and (event.get('actor') or {}).get('id') == run['executor']
             and (event.get('reason_digest') or {}).get('length') == len(mid)
             and (event.get('reason_digest') or {}).get('sha256') == digest]
    if node['id'] != receipt['node'] or len(starts) != 1 or len(found) != 1:
        return False
    backend.dispatch_ledger.confirm_graph_submission(run['id'], mid, found[0]['event_id'])
    return True


def submit(backend, run_id, mid):
    """Claim once; recover a lost reply by reading, never repeating the checks."""
    store = backend.store
    try:
        run = store.get_run(run_id)
        receipt = backend.dispatch_ledger.graph_run(run_id)
        if receipt is None:
            return False
        task = store.get_task(run['task_id'])
        session = store.get_session(run['session_id'])
        turn = store.get_turn(run_id)
        found = rows(store, """SELECT m.* FROM messages m JOIN session_messages sm ON sm.mid=m.mid
            JOIN idempotency i ON i.key=m.mid WHERE m.mid=? AND sm.session_id=?
              AND m.kind='handoff' AND i.principal='@anpai-turns' AND i.method='INTERNAL'
              AND i.path='/messages/turn' AND json_extract(i.response,'$.turn_id')=?""",
                     mid, run['session_id'], run_id)
        if (len(found) != 1 or handoff_id(backend, run_id) != mid
                or run['status'] != 'done' or turn['state'] != 'succeeded'
                or turn['session_id'] != run['session_id'] or session['bot_id'] != run['executor']
                or found[0]['from'] != run['executor'] or found[0]['to'] != task['owner_bot']
                or found[0]['thread'] != run['task_id']
                or receipt.get('run_id') != run_id
                or task.get('graph_ref') != {key: receipt.get(key) for key in ('project', 'node')}
                or type(receipt.get('attempt')) is not int or receipt['attempt'] < 1
                or not isinstance(receipt.get('event_id'), str) or not receipt['event_id']):
            return False
        # Ensure the persisted handoff itself is readable; its text never supplies identity.
        load_text(backend, json.loads(found[0]['body_ref']))
        root = graph_dispatch._project_root(backend, task['graph_ref'])
        project = graph_dispatch._controller(root, 'read-project')
        if project['project_root'] != str(root) or project['project']['id'] != receipt['project']:
            return False
        claimed = []

        def claim():
            claimed.append(True)
            return 201, {'run_id': run_id, 'handoff_id': mid}

        store.execute_idempotent(*_CLAIM, run_id, {'run_id': run_id, 'handoff_id': mid}, claim,
                                 expires_at='9999-12-31T23:59:59Z')
        if not claimed:
            return _recover_submission(backend, root, run, receipt, mid)
        result = graph_dispatch._controller(
            root, 'submit', receipt['node'], '--actor', run['executor'], '--summary', mid,
            '--expected-attempt', str(receipt['attempt']),
            '--expected-start-event-id', receipt['event_id'], timeout=None)
        if (result.get('created') is True and result.get('state') == 'submitted'
                and result.get('node_id') == receipt['node'] and result.get('attempt') == receipt['attempt']
                and isinstance(result.get('event_id'), str) and result['event_id']):
            backend.dispatch_ledger.confirm_graph_submission(run_id, mid, result['event_id'])
            return True
        return False
    except (APIError, StoreError, OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        # Controller diagnostics and handoff content may contain private data.
        _LOG.warning('Graph handoff was not submitted')
        return False


def submit_finished(backend, run_id):
    mid = handoff_id(backend, run_id)
    return submit(backend, run_id, mid) if mid else False


def recover_finished(backend, run_id):
    """Replay only an existing claim; never initiate checks on an explicit Run replay."""
    mid = handoff_id(backend, run_id)
    if not mid or not backend.dispatch_ledger.graph_handoff_claimed(run_id, mid):
        return False
    return submit(backend, run_id, mid)
