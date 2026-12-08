"""Window-only Graph catalog and verified, project-bound evidence reads."""
import base64
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import sys

from core.api import APIError
from core.store import StoreError
from core.store.graph_read import (
    GraphReadError, load_manifest, open_project_root, verify_directory, verify_file, verify_head,
)
from .events import atomic, rows
from .graph_rerun_lookup import find_unstarted
from .registry import caller
from .tasks import header


PROJECT = re.compile(r'[a-z0-9][a-z0-9-]{0,63}\Z')
NODE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,95}\Z')
HASH = re.compile(r'[a-f0-9]{64}\Z')
EVIDENCE = re.compile(r'[a-f0-9]{20}-[a-f0-9]{64}\Z')
MAX_PROJECTS = 256
MAX_CONFIG = 65536
MAX_CURSOR = 1024
STATUSES = frozenset(('planned', 'ready', 'running', 'submitted', 'rework', 'blocked',
                      'failed', 'accepted', 'superseded'))
ERROR_STATUS = {'EVIDENCE_NOT_FOUND': 404, 'EVIDENCE_CHANGED': 409,
                'EVIDENCE_OUTSIDE_PROJECT': 403, 'GRAPH_BINDING_MISMATCH': 409}


def digest(value):
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'),
                     allow_nan=False).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


def denied(code):
    raise APIError(ERROR_STATUS.get(code, 503), code)


def reference_path(value):
    if (not isinstance(value, str) or not value or value.startswith('/') or '\\' in value
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)):
        denied('EVIDENCE_OUTSIDE_PROJECT')
    parts = value.split('/')
    if any(part in ('', '.', '..') for part in parts) or PurePosixPath(value).is_absolute():
        denied('EVIDENCE_OUTSIDE_PROJECT')
    return value


def page(items, query, scope, version):
    if query.keys() - {'cursor', 'limit'}:
        raise APIError(400, 'INVALID_REQUEST')
    try:
        raw_limit = str(query.get('limit', '50'))
        if not re.fullmatch(r'[0-9]{1,2}', raw_limit):
            raise ValueError()
        limit = int(raw_limit)
        if not 1 <= limit <= 50:
            raise ValueError()
        offset = 0
        cursor = query.get('cursor')
        if cursor is not None:
            if not isinstance(cursor, str) or len(cursor) > MAX_CURSOR:
                raise ValueError()
            raw = base64.b64decode(cursor + '=' * (-len(cursor) % 4), altchars=b'-_', validate=True)
            payload = json.loads(raw)
            if (not isinstance(payload, dict) or set(payload) != {'scope', 'version', 'offset'}
                    or payload['scope'] != scope or type(payload['offset']) is not int
                    or payload['offset'] < 1):
                raise ValueError()
            if payload['version'] != version:
                raise APIError(410, 'CURSOR_EXPIRED')
            if payload['offset'] > len(items):
                raise ValueError()
            offset = payload['offset']
    except (ValueError, TypeError, UnicodeError, json.JSONDecodeError):
        raise APIError(400, 'INVALID_REQUEST') from None
    end = offset + limit
    following = None
    if end < len(items):
        raw = json.dumps({'scope': scope, 'version': version, 'offset': end},
                         separators=(',', ':')).encode()
        following = base64.urlsafe_b64encode(raw).decode().rstrip('=')
    return {'items': items[offset:end], 'next_cursor': following}


def configured(connection, workspace):
    """The built-in Graph's configured projects by id and root, read without a caller.

    Raises ValueError, TypeError, OSError or UnicodeError for a configuration
    that cannot be used; no configuration file is an empty mapping."""
    try:
        fd = os.open(connection.cwd / 'projects.json', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {}
    with os.fdopen(fd, 'rb') as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ValueError()
        raw = source.read(MAX_CONFIG + 1)
    values = json.loads(raw)
    if len(raw) > MAX_CONFIG or not isinstance(values, dict) or len(values) > MAX_PROJECTS:
        raise ValueError()
    result = {}
    for project, relative in values.items():
        if not isinstance(project, str) or not PROJECT.fullmatch(project):
            raise ValueError()
        if not isinstance(relative, str) or not relative or '\x00' in relative:
            raise ValueError()
        path = Path(relative)
        if path.is_absolute() or '..' in path.parts:
            raise ValueError()
        root = workspace / path
        if root.resolve() != root:
            raise ValueError()
        result[project] = root
    if len(result) != len(set(result.values())):
        raise ValueError()
    return result


class Reader:
    def __init__(self, backend, headers):
        if header(headers, 'X-Anpai-Session') is not None:
            raise APIError(403, 'FORBIDDEN')
        caller(headers)
        self.backend = backend
        self.runtime = getattr(backend, 'm3', None)
        self.connection = getattr(self.runtime, 'graph_builtin', None)
        self.authorize()
        self.controller, workspace = self.connection.manifest['run'][-2:]
        self.workspace = Path(workspace)
        if (not self.workspace.is_absolute() or self.workspace.resolve() != self.workspace):
            denied('GRAPH_SOURCE_UNAVAILABLE')

    def authorize(self):
        runtime = self.runtime
        if (runtime is None or self.connection is None
                or runtime.graph_builtin is not self.connection
                or runtime.host.connections.get('graph') is not self.connection):
            raise APIError(403, 'FORBIDDEN')
        access = runtime.authorize('graph')
        if not access.enabled or 'panels.update' not in access.grants:
            raise APIError(403, 'FORBIDDEN')

    def projects(self):
        try:
            return configured(self.connection, self.workspace)
        except (ValueError, TypeError, OSError, UnicodeError):
            denied('GRAPH_SOURCE_UNAVAILABLE')

    def project(self, name):
        if not PROJECT.fullmatch(name):
            raise APIError(400, 'INVALID_REQUEST')
        root = self.projects().get(name)
        if root is None:
            raise APIError(404, 'NOT_FOUND')
        summary = self.read(root, 'read-project')
        if summary.get('project', {}).get('id') != name:
            denied('GRAPH_BINDING_MISMATCH')
        return root, summary

    def read(self, root, command, *args):
        python = [sys.executable, '-I', '-B']
        vendor = Path(self.controller).parent / 'vendor'
        if vendor.is_dir():
            python += ['-S', '-c', 'import runpy,sys; sys.path.insert(0,sys.argv.pop(1)); '
                       "runpy.run_path(sys.argv.pop(1),run_name='__main__')", str(vendor)]
        try:
            descriptor = open_project_root(root)
            try:
                run = subprocess.run([*python, self.controller, '__graph_read_service', '--project', str(root),
                                      '--bound-root-fd', str(descriptor), '--format', 'json', command, *args],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, pass_fds=(descriptor,), timeout=10, check=False)
            finally:
                os.close(descriptor)
            if len(run.stdout) > 32 * 1024 * 1024:
                raise ValueError()
            result = json.loads(run.stdout)
            if not isinstance(result, dict):
                raise ValueError()
            if (run.returncode and result.get('ok') is False
                    and isinstance(result.get('error'), str)
                    and result['error'].partition(':')[0] == 'graph_changed_retry'):
                raise APIError(409, 'GRAPH_SNAPSHOT_CHANGED')
            if run.returncode:
                raise ValueError()
            if result.get('ok') is not True or result['result']['project_root'] != str(root):
                raise ValueError()
            return result['result']
        except (GraphReadError, OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
            denied('GRAPH_SOURCE_UNAVAILABLE')

    def consistent(self, name, root, expected, other=None):
        if other is not None and snapshot(other) != snapshot(expected):
            raise APIError(409, 'GRAPH_SNAPSHOT_CHANGED')
        latest_root, latest = self.project(name)
        if latest_root != root or snapshot(latest) != snapshot(expected):
            raise APIError(409, 'GRAPH_SNAPSHOT_CHANGED')
        self.authorize()


def snapshot(value):
    try:
        graph = value['graph']
        if not HASH.fullmatch(graph['sha256']) or type(graph['revision']) is not int:
            raise ValueError()
        return [graph['revision'], graph['sha256'], value['event_cursor']]
    except (KeyError, TypeError, ValueError):
        denied('GRAPH_SOURCE_UNAVAILABLE')


def project_list(backend, params, query, body, headers):
    reader = Reader(backend, headers)
    roots = reader.projects()
    items, versions = [], []
    for name, root in sorted(roots.items()):
        _, summary = reader.project(name)
        items.append({'id': name, 'short_name': summary['project']['short_name']})
        versions.append([name, snapshot(summary)])
    if reader.projects() != roots:
        raise APIError(409, 'GRAPH_SNAPSHOT_CHANGED')
    reader.authorize()
    version = digest(['projects', items, versions])
    return 200, {'version': version, **page(items, query, ['projects'], version)}


def _rerun_visible(backend, project, item):
    # Use exactly the action and binding authorization used by POST.
    from core.gate import gate_for
    from .m3_routes import _require_rerun_access, _rerun_binding
    ref = {'project': project, 'node': item['id']}
    request = {'target': {'kind': 'plugin', 'plugin_id': 'graph'}, 'action': 'rerun_node',
               'arguments': {**ref, 'expected_status': 'rework', 'expected_attempt': item['latest_attempt'] - 1}}
    gate = getattr(backend, 'action_gate', None) or gate_for(backend.store)
    try:
        if gate.filter_request(request) != request:
            return False
        _require_rerun_access(backend, request, gate)
        _rerun_binding(backend, ref, 'local')
        return True
    except (APIError, StoreError, ValueError, TypeError, KeyError):
        return False


def node_list(backend, params, query, body, headers):
    reader = Reader(backend, headers)
    project = params['project']
    root, summary = reader.project(project)
    directory = reader.read(root, 'read-node-directory')
    reader.consistent(project, root, summary, directory)
    try:
        items = [{key: node[key] for key in ('id', 'short_name', 'status', 'latest_attempt')}
                 for node in directory['nodes']]
        if (len(items) != directory['node_count'] or len({item['id'] for item in items}) != len(items)
                or any(not isinstance(x['id'], str) or not NODE.fullmatch(x['id'])
                       or x['status'] not in STATUSES
                       or (x['latest_attempt'] is not None and
                           (type(x['latest_attempt']) is not int or x['latest_attempt'] < 1)) for x in items)):
            raise ValueError()
        items.sort(key=lambda item: item['id'])
    except (KeyError, ValueError, TypeError):
        denied('GRAPH_SOURCE_UNAVAILABLE')
    # Only inspect nodes that have a potentially pending panel action. Controller
    # reads happen outside the local writer transaction and must share the exact
    # directory snapshot; the final recovery path repeats every check.
    candidates = rows(backend.store, "SELECT json_extract(arguments,'$.node') AS node, "
                      "json_extract(arguments,'$.expected_attempt') AS attempt FROM action_invocations "
                      "WHERE principal='local' AND target_kind='plugin' AND plugin_id='graph' "
                      "AND action='rerun_node' AND status IN ('unknown','failed') "
                      "AND json_extract(arguments,'$.project')=?", project)
    possible = {(item['node'], item['attempt']) for item in candidates
                if isinstance(item['node'], str) and type(item['attempt']) is int}
    observations = []
    access = backend.m3.authorize('graph')
    if access.enabled and 'actions.invoke' in access.grants:
        for item in items:
            attempt = item['latest_attempt']
            if (item['status'] != 'running' or not isinstance(attempt, int) or attempt < 2
                    or (item['id'], attempt - 1) not in possible or not _rerun_visible(backend, project, item)):
                continue
            try:
                detail = reader.read(root, 'read-node', item['id'])
                if snapshot(detail) != snapshot(summary):
                    raise APIError(409, 'GRAPH_SNAPSHOT_CHANGED')
                observations.append((item, detail['node']))
            except APIError as exc:
                if exc.code == 'GRAPH_SNAPSHOT_CHANGED':
                    raise
                # A missing proof is not permission to suggest a retry.
                continue
            except (KeyError, TypeError):
                continue
    if observations:
        with atomic(backend.store):
            access = backend.m3.authorize('graph')
            if access.enabled and 'actions.invoke' in access.grants:
                for item, detail in observations:
                    ref = {'project': project, 'node': item['id']}
                    if (_rerun_visible(backend, project, item)
                            and find_unstarted(backend, ref, item['latest_attempt'] - 1, detail)):
                        item['rerun_recoverable'] = True
        reader.consistent(project, root, summary)
        access = backend.m3.authorize('graph')
        for item, _detail in observations:
            if (not access.enabled or 'actions.invoke' not in access.grants
                    or not _rerun_visible(backend, project, item)):
                item.pop('rerun_recoverable', None)
    recoverable = [item['id'] for item in items if item.get('rerun_recoverable')]
    version_input = ['nodes', project, snapshot(summary)]
    if recoverable:
        version_input.append(recoverable)
    version = digest(version_input)
    return 200, {'project': project, 'version': version,
                 **page(items, query, ['nodes', project], version)}


def selection(params):
    project, node, number = params['project'], params['node'], params['attempt']
    if not PROJECT.fullmatch(project) or not NODE.fullmatch(node) or not re.fullmatch(r'[1-9][0-9]{0,8}', number):
        raise APIError(400, 'INVALID_REQUEST')
    return project, node, int(number)


def submission_events(reader, root, summary, project, submissions):
    """Use the controller's chain-checked events and compare its tail to the safe head."""
    wanted = {item['event_id'] for item in submissions}
    found = {}
    before = []
    for number in range(128):
        page = reader.read(root, 'read-events', '--limit', '500', *before)
        if snapshot(page) != snapshot(summary):
            raise APIError(409, 'GRAPH_SNAPSHOT_CHANGED')
        events = page['events']
        if number == 0:
            if not events or events[-1]['event_id'] != summary['event_cursor']:
                denied('GRAPH_BINDING_MISMATCH')
            ledger = reference_path(page['ledger_path'])
            head = str(PurePosixPath(ledger).parent / 'ledger-head.json')
            try:
                verify_head(root, head, project, events[-1])
            except GraphReadError as exc:
                denied(exc.code)
        for event in events:
            if event['event_id'] in wanted:
                found[event['event_id']] = event
        if wanted <= found.keys():
            return found
        if not page['page']['has_more'] or not events:
            break
        before = ['--before', page['page']['before_cursor']]
    denied('GRAPH_BINDING_MISMATCH')


def evidence_rows(reader, project, node, attempt):
    root, summary = reader.project(project)
    directory = reader.read(root, 'read-node-directory')
    if not any(item['id'] == node for item in directory['nodes']):
        raise APIError(404, 'NOT_FOUND')
    result = reader.read(root, 'read-node', node)
    reader.consistent(project, root, summary, directory)
    reader.consistent(project, root, summary, result)
    record = next((item for item in result['node']['attempts'] if item['attempt'] == attempt), None)
    if record is None or not record['submissions']:
        denied('EVIDENCE_NOT_FOUND')
    events = submission_events(reader, root, summary, project, record['submissions'])
    latest_attempt = max(item['attempt'] for item in result['node']['attempts'])
    scope = digest([project, node, attempt])[:20]
    items = []
    read_paths = {}
    for submission in record['submissions']:
        try:
            event = events[submission['event_id']]
            metadata = event['metadata']
            prefix = f'4.eval/control/evidence/{node}/attempt-{attempt:03d}/'
            path = reference_path(submission['manifest_path'])
            if (not path.startswith(prefix) or event['event_type'] != 'node_submitted'
                    or event['project_id'] != project or event['node_id'] != node
                    or event['attempt'] != attempt or metadata['manifest_path'] != path
                    or path not in event['evidence_refs'] or event['schema_version'] != '1.0'
                    or type(event['graph_revision']) is not int or event['graph_revision'] < 1
                    or not isinstance(event['graph_sha256'], str) or not HASH.fullmatch(event['graph_sha256'])
                    or not isinstance(metadata['node_spec_sha256'], str)
                    or not HASH.fullmatch(metadata['node_spec_sha256'])
                    or metadata['manifest_sha256'] != submission['manifest_sha256']):
                denied('GRAPH_BINDING_MISMATCH')
            manifest = load_manifest(root, submission['manifest_path'], submission['manifest_sha256'],
                                     project, node, attempt)
            # The event binds the manifest hash. The executor projection may omit display values.
            if (manifest.get('schema_version') != event['schema_version']
                    or manifest.get('graph_revision') != event['graph_revision']
                    or manifest.get('graph_sha256') != event['graph_sha256']
                    or manifest.get('node_spec_sha256') != metadata['node_spec_sha256']
                    or not isinstance(manifest.get('checks'), list)
                    or not all(isinstance(check, dict) and check.get('passed') is True
                               for check in manifest['checks'])):
                denied('GRAPH_BINDING_MISMATCH')
            for kind in ('artifacts', 'evidence'):
                descriptors = manifest[kind]
                if not isinstance(descriptors, list) or not descriptors:
                    denied('GRAPH_BINDING_MISMATCH')
                for index, descriptor in enumerate(descriptors):
                    path = reference_path(descriptor['source_path'])
                    sha = descriptor['sha256']
                    typ = descriptor['type']
                    if typ not in ('file', 'directory') or not isinstance(sha, str) or not HASH.fullmatch(sha):
                        denied('GRAPH_BINDING_MISMATCH')
                    item_id = scope + '-' + digest([submission['event_id'], kind, index, path, sha, typ])
                    items.append({'id': item_id, 'path': path, 'kind': kind,
                                  'type': typ, 'submitted_sha256': sha})
                    read_paths[item_id] = path
                    if attempt != latest_attempt:
                        snapshot_path = reference_path(descriptor['snapshot_path'])
                        snapshot_prefix = f'{PurePosixPath(submission["manifest_path"]).parent}/snapshots/'
                        if not snapshot_path.startswith(snapshot_prefix):
                            denied('GRAPH_BINDING_MISMATCH')
                        read_paths[item_id] = snapshot_path
        except GraphReadError as exc:
            denied(exc.code)
        except (KeyError, TypeError, ValueError):
            denied('GRAPH_BINDING_MISMATCH')
    items.sort(key=lambda item: item['id'])
    reader.consistent(project, root, summary)
    version = digest(['evidence', project, node, attempt, snapshot(summary), items])
    return root, summary, items, version, read_paths


def evidence_list(backend, params, query, body, headers):
    reader = Reader(backend, headers)
    project, node, attempt = selection(params)
    _, _, items, version, _ = evidence_rows(reader, project, node, attempt)
    return 200, {'project': project, 'node': node, 'attempt': attempt, 'version': version,
                 **page(items, query, ['evidence', project, node, attempt], version)}


def evidence_detail(backend, params, query, body, headers):
    reader = Reader(backend, headers)
    project, node, attempt = selection(params)
    evidence = params['evidence']
    if not EVIDENCE.fullmatch(evidence) or set(query) != {'version'} or not HASH.fullmatch(query['version']):
        raise APIError(400, 'INVALID_REQUEST')
    if not evidence.startswith(digest([project, node, attempt])[:20] + '-'):
        denied('GRAPH_BINDING_MISMATCH')
    root, summary, items, version, read_paths = evidence_rows(reader, project, node, attempt)
    if query['version'] != version:
        raise APIError(409, 'GRAPH_SNAPSHOT_CHANGED')
    item = next((item for item in items if item['id'] == evidence), None)
    if item is None:
        denied('EVIDENCE_NOT_FOUND')
    try:
        verify = verify_file if item['type'] == 'file' else verify_directory
        current = verify(root, read_paths[evidence], item['submitted_sha256'])
    except GraphReadError as exc:
        denied(exc.code)
    reader.consistent(project, root, summary)
    return 200, {'project': project, 'node': node, 'attempt': attempt, 'version': version,
                 **item, 'current_sha256': current, 'verified': True}


OPERATIONS = {'get_graph_projects': project_list, 'get_graph_nodes': node_list,
              'get_graph_evidence': evidence_list, 'get_graph_evidence_detail': evidence_detail}
