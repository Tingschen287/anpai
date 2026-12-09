"""Read-only reconciliation of a Graph start to its original panel action."""
import hashlib
import json

from core.store import StoreError

from .events import rows


def _receipt(backend, action_id, stage):
    found = rows(backend.store, "SELECT response FROM idempotency WHERE principal=? AND method='INTERNAL' "
                 "AND path=? AND key=?", '@anpai-graph-rerun', '/graph/rerun/' + stage, action_id)
    return json.loads(found[0]['response']) if found else None


def find_bound(backend, ref, expected_attempt, node):
    """Return the unique tagged action and its verified Run, if any.

    The caller owns authorization, the writer lock for an actual recovery, and
    a controller snapshot check. This helper never changes either ledger.
    """
    try:
        if (not isinstance(ref, dict) or set(ref) != {'project', 'node'}
                or type(expected_attempt) is not int or expected_attempt < 1
                or node['id'] != ref['node'] or node['status'] != 'running'
                or node['attempts'][-1]['attempt'] != expected_attempt + 1):
            return None
        latest = node['status_history'][-1]
        actor = latest['actor']
        if (latest['event_type'] != 'node_started' or latest['attempt'] != expected_attempt + 1
                or not isinstance(latest['event_id'], str) or not latest['event_id']
                or not isinstance(actor, dict) or not isinstance(actor.get('id'), str) or not actor['id']
                or not isinstance(actor.get('model'), str) or not actor['model']):
            return None
        digest = latest['reason_digest']
        if not isinstance(digest, dict) or backend.dispatch_ledger.has_unlinked_graph_runs(ref):
            return None
        attempts = backend.dispatch_ledger.graph_attempts(ref)
        related = [item for item in attempts if item.get('attempt') == expected_attempt + 1
                   or item.get('event_id') == latest['event_id']]
        candidates = rows(backend.store, "SELECT id FROM action_invocations WHERE principal='local' "
                          "AND target_kind='plugin' AND plugin_id='graph' AND action='rerun_node' "
                          "AND effect='local' AND outcome='allow' AND shadow=0 AND executed=1 "
                          "AND status IN ('unknown','failed') "
                          "AND json_extract(arguments,'$.project')=? AND json_extract(arguments,'$.node')=? "
                          "AND json_extract(arguments,'$.expected_status')='rework' "
                          "AND json_extract(arguments,'$.expected_attempt')=?",
                          ref['project'], ref['node'], expected_attempt)
        matches = []
        for candidate in candidates:
            action_id = candidate['id']
            reason = 'anpai-graph-rerun:' + action_id
            if (digest.get('length') != len(reason)
                    or digest.get('sha256') != hashlib.sha256(reason.encode('utf-8')).hexdigest()):
                continue
            if _receipt(backend, action_id, 'invoked') != {'action_id': action_id}:
                continue
            action = backend.store.get_action_invocation(action_id)
            if action['arguments'] != {**ref, 'expected_status': 'rework', 'expected_attempt': expected_attempt}:
                continue
            if (action['status'] == 'failed'
                    and _receipt(backend, action_id, 'recoverable') != {'action_id': action_id}):
                continue
            linked = _receipt(backend, action_id, 'run')
            if linked is None:
                if related:
                    continue
            else:
                if (not isinstance(linked, dict) or set(linked) != {'action_id', 'run_id'}
                        or linked['action_id'] != action_id or not isinstance(linked['run_id'], str)
                        or not linked['run_id'] or len(related) != 1):
                    continue
                run = backend.store.get_run(linked['run_id'])
                graph = backend.dispatch_ledger.graph_run(linked['run_id'])
                task = backend.store.get_task(run['task_id'])
                events = rows(backend.store, "SELECT data FROM lifecycle_events WHERE kind='run.created' "
                              "AND json_extract(data,'$.id')=?", run['id'])
                if len(events) != 1:
                    continue
                created = json.loads(events[0]['data'])
                if (not isinstance(created, dict) or created.get('id') != run['id']
                        or created.get('task_id') != run['task_id'] or created.get('executor') != run['executor']
                        or created.get('session_id') != run['session_id'] or created.get('model') != actor['model']
                        or not isinstance(graph, dict) or related[0] != graph
                        or graph.get('run_id') != run['id'] or graph.get('project') != ref['project']
                        or graph.get('node') != ref['node'] or graph.get('attempt') != expected_attempt + 1
                        or graph.get('event_id') != latest['event_id'] or task.get('graph_ref') != ref
                        or run['executor'] != actor['id']):
                    continue
            matches.append((action, linked))
        return matches[0] if len(matches) == 1 else None
    except (KeyError, IndexError, TypeError, ValueError, UnicodeError, StoreError):
        return None


def find_unstarted(backend, ref, expected_attempt, node):
    """Return the action only if its tagged start has no possible linked Run."""
    bound = find_bound(backend, ref, expected_attempt, node)
    return bound[0] if bound and bound[1] is None else None
