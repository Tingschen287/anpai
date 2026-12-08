"""Confirm a panel rerun only from its own verified Graph submission."""
import hashlib
import json
import subprocess

from core.api import APIError
from core.store import StoreError

from . import graph_dispatch, graph_handoff
from .events import atomic, rows


def _receipt(store, action_id, stage):
    found = rows(store, "SELECT status_code,response FROM idempotency WHERE principal='@anpai-graph-rerun' "
                 "AND method='INTERNAL' AND path=? AND key=?", '/graph/rerun/' + stage, action_id)
    if found and found[0]['status_code'] != 201:
        raise ValueError('invalid internal receipt status')
    return json.loads(found[0]['response']) if found else None


def _matches(digest, text):
    return (isinstance(digest, dict) and digest.get('length') == len(text)
            and digest.get('sha256') == hashlib.sha256(text.encode('utf-8', 'surrogatepass')).hexdigest())


def _local_evidence(backend, action_id):
    """Snapshot all ledger evidence under a short transaction."""
    store, ledger = backend.store, backend.dispatch_ledger
    if not isinstance(action_id, str) or not action_id:
        return None
    saved = store.get_action_invocation(action_id)
    if (saved['target_kind'] != 'plugin' or saved['plugin_id'] != 'graph'
            or saved['action'] != 'rerun_node' or saved['effect'] != 'local'
            or saved['outcome'] != 'allow' or saved['shadow'] or not saved['executed']
            or saved['status'] not in ('unknown', 'failed')):
        return None
    args = saved['arguments']
    if (not isinstance(args, dict) or args.get('expected_status') != 'rework'
            or type(args.get('expected_attempt')) is not int or args['expected_attempt'] < 1):
        return None
    ref = {'project': args.get('project'), 'node': args.get('node')}
    linked = _receipt(store, action_id, 'run')
    if (not isinstance(linked, dict) or set(linked) != {'action_id', 'run_id'}
            or linked['action_id'] != action_id or not isinstance(linked['run_id'], str)
            or not linked['run_id']):
        return None
    run_id = linked['run_id']
    if _receipt(store, action_id, 'not-sent') is not None:
        return None
    confirmed = _receipt(store, action_id, 'confirmed')
    base = {'saved': saved, 'ref': ref, 'linked': linked, 'confirmed': confirmed}
    if confirmed is not None:
        return base
    run, turn = store.get_run(run_id), store.get_turn(run_id)
    task = store.get_task(run['task_id'])
    session = store.get_session(run['session_id'])
    created = rows(store, "SELECT data FROM lifecycle_events WHERE kind='run.created' "
                   "AND json_extract(data,'$.id')=?", run_id)
    if len(created) != 1:
        return None
    original = json.loads(created[0]['data'])
    graph = ledger.graph_run(run_id)
    if (run['id'] != run_id or run['status'] != 'done' or turn['id'] != run_id
            or turn['state'] != 'succeeded' or turn['session_id'] != run['session_id']
            or session['id'] != run['session_id'] or session['bot_id'] != run['executor']
            or session['bot_version'] != run['bot_version'] or task['graph_ref'] != ref
            or original.get('id') != run_id or original.get('executor') != run['executor']
            or original.get('session_id') != run['session_id'] or original.get('task_id') != run['task_id']
            or not isinstance(original.get('model'), str) or not original['model']
            or not isinstance(graph, dict) or graph.get('run_id') != run_id
            or graph.get('project') != ref['project'] or graph.get('node') != ref['node']
            or type(graph.get('attempt')) is not int
            or graph['attempt'] != args['expected_attempt'] + 1
            or not isinstance(graph.get('event_id'), str) or not graph['event_id']):
        return None
    submission = ledger.graph_submission(run_id)
    if (not isinstance(submission, dict) or set(submission) != {'run_id', 'handoff_id', 'event_id'}
            or submission['run_id'] != run_id or not isinstance(submission['handoff_id'], str)
            or not submission['handoff_id'] or not isinstance(submission['event_id'], str)
            or not submission['event_id'] or submission['event_id'] == graph['event_id']):
        return None
    mid = submission['handoff_id']
    if graph_handoff.handoff_id(backend, run_id) != mid or not ledger.graph_handoff_claimed(run_id, mid):
        return None
    messages = rows(store, "SELECT m.* FROM messages m JOIN session_messages sm ON sm.mid=m.mid "
                    "WHERE m.mid=? AND sm.session_id=? AND m.kind='handoff'", mid, run['session_id'])
    if (len(messages) != 1 or messages[0]['from'] != run['executor']
            or messages[0]['to'] != task['owner_bot'] or messages[0]['thread'] != task['id']):
        return None
    return {**base, 'run': run, 'turn': turn, 'task': task, 'session': session,
            'original': original, 'graph': graph, 'submission': submission, 'messages': messages}


def confirm_completed(backend, action):
    """Confirm from verified handoff evidence without holding a writer during controller reads."""
    store = backend.store
    try:
        action_id = action['id']
        # A nested caller must leave its transaction before asking the controller.
        with store._lock:
            if store._conn.in_transaction:
                return False
        with atomic(store):
            evidence = _local_evidence(backend, action_id)
        if evidence is None:
            return False
        linked = evidence['linked']
        if evidence['confirmed'] is not None:
            return evidence['confirmed'] == linked
        ref, run = evidence['ref'], evidence['run']
        graph, original = evidence['graph'], evidence['original']
        submission, mid = evidence['submission'], evidence['submission']['handoff_id']
        root = graph_dispatch._project_root(backend, ref)
        project = graph_dispatch._controller(root, 'read-project')
        if project['project_root'] != str(root) or project['project']['id'] != ref['project']:
            return False
        node = graph_dispatch._controller(root, 'read-node', ref['node'])['node']
        if node['id'] != ref['node'] or not isinstance(node['status_history'], list):
            return False
        history = [event for event in node['status_history'] if isinstance(event, dict)]
        starts = [e for e in history if e.get('event_type') == 'node_started'
                  and e.get('attempt') == graph['attempt']]
        submits = [e for e in history if e.get('event_type') == 'node_submitted'
                   and e.get('attempt') == graph['attempt']]
        if (len(starts) != 1 or len(submits) != 1 or history.index(starts[0]) >= history.index(submits[0])
                or not isinstance(starts[0].get('actor'), dict)
                or not isinstance(submits[0].get('actor'), dict)
                or starts[0].get('event_id') != graph['event_id']
                or starts[0]['actor'].get('id') != run['executor']
                or starts[0]['actor'].get('model') != original['model']
                or not _matches(starts[0].get('reason_digest'), 'anpai-graph-rerun:' + action_id)
                or submits[0].get('event_id') != submission['event_id']
                or submits[0]['actor'].get('id') != run['executor']
                or not _matches(submits[0].get('reason_digest'), mid)):
            return False
        with atomic(store):
            current = _local_evidence(backend, action_id)
            if current is None:
                return False
            if current['confirmed'] is not None:
                # Another verifier may have committed the same immutable receipt.
                return (current['confirmed'] == linked == current['linked']
                        and current['saved'] == evidence['saved'])
            if current != evidence:
                return False
            status, recorded = store.execute_idempotent(
                '@anpai-graph-rerun', 'INTERNAL', '/graph/rerun/confirmed', action_id, linked,
                lambda: (201, linked), expires_at='9999-12-31T23:59:59Z')
            return status == 201 and recorded == linked
    except (APIError, StoreError, OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        return False
