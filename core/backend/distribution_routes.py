"""Distribution registry, sync and check over the M5 ledger; formats live in core.distribute.

Window-only like every M5 route. Nothing reaches a CLI's files until sync finds
an adapter, a registered root and a safe destination for that cell. Only the
test control registers roots so far; a CLI without one is `unregistered`."""
from pathlib import Path
import uuid

from core.api import APIError
from core.backend.registry import caller, listing, validate
from core.connectors._environment import read_keychain
from core.connectors._mcp_launch import launch
from core.distribute import references, sync
from core.gate import GRAPH_RERUN
from core.intake.content import ContentFiles
from core.store import StoreError

from .redact import action_history

PENDING = 'pending'  # reported in place of a NULL success hash: the contract wants a string
_ACTION = ('core', None, 'start_connector')
_PARAMETERS = {'type': 'object', 'properties': {'distribution_id': {'type': 'string', 'minLength': 1}},
               'required': ['distribution_id'], 'additionalProperties': False}
_ROOTS = 'cli_roots must map CLI names to absolute directory paths'


def _view(item):
    return {**item, 'last_hash': item['last_hash'] or PENDING}


def configure(backend, cli_roots):
    """Register each CLI's root (its own HOME), resolved so no component is a link."""
    for cli, value in cli_roots.items():
        if not isinstance(cli, str) or not cli or not isinstance(value, str) or not Path(value).is_absolute():
            raise ValueError(_ROOTS)
    roots = {cli: Path(value).resolve(strict=True) for cli, value in cli_roots.items()}
    if not all(root.is_dir() for root in roots.values()):
        raise ValueError(_ROOTS)
    backend.distribution_roots = roots


def get_distribution(backend, params, query, body, headers):
    caller(headers)
    return listing(backend.store, 'distributions', query, lambda store, item_id: _view(store.m5.get_distribution(item_id)))


def post_distribution(backend, params, query, body, headers):
    caller(headers)
    validate('DistributionInput', body)
    item_id = uuid.uuid4().hex

    def run():
        if body['kind'] == 'mcp':
            try:
                references.parse(ContentFiles(backend.data_dir).read(body['source']))
            except ValueError:
                raise APIError(400, 'INVALID_REQUEST') from None
        return 201, _view(backend.store.m5.create_distribution({**body, 'id': item_id}))
    return backend.once('post_distribution', params, headers, body, run)[:2]


def post_distribution_sync(backend, params, query, body, headers):
    caller(headers)
    if body is not None:
        raise APIError(400, 'INVALID_REQUEST')

    def run():
        issues = sync.run(backend, write=True)
        return 201, {'id': uuid.uuid4().hex, 'passed': not issues, 'issues': issues}
    return backend.once('post_distribution_sync', params, headers, None, run)[:2]


def get_distribution_check(backend, params, query, body, headers):
    caller(headers)
    issues = sync.run(backend, write=False)
    return 200, {'id': uuid.uuid4().hex, 'passed': not issues, 'issues': issues}


def startup(backend):
    catalog = backend.action_gate.catalog
    if GRAPH_RERUN in catalog and ('core', None, 'notify') in catalog:
        catalog.setdefault(_ACTION, {'effect': 'local', 'outcome': 'allow', 'parameters': _PARAMETERS})


def start_connector(backend, params, query, body, headers):
    """Window-only, idempotent startup of a synced local MCP configuration."""
    from .m3_routes import _action_view

    principal = caller(headers)
    if params or query:
        raise APIError(400, 'INVALID_REQUEST')
    gate, store = backend.action_gate, backend.store
    args = body['arguments']
    if set(args) != {'distribution_id'} or not isinstance(args['distribution_id'], str) or not args['distribution_id']:
        raise APIError(400, 'INVALID_REQUEST')

    def prepare():
        verdict = gate.evaluate(body)
        if (verdict['effect'], verdict['outcome']) != ('local', 'allow'):
            raise APIError(403, 'FORBIDDEN')
        if store.m5.get_distribution(args['distribution_id'])['kind'] != 'mcp':
            raise APIError(409, 'CONFLICT')
        saved = store.create_action_invocation(uuid.uuid4().hex, principal, body['target'],
            body['action'], args, effect='local', outcome='allow', status='queued', shadow=False)
        return 201, _action_view(backend, saved)

    with gate.local_action_lock:
        status, recorded, fresh = backend.once('post_actions', params, headers, body, prepare)
        action_id = recorded['id']
        if fresh:
            item = store.m5.get_distribution(args['distribution_id'])
            store.start_local_action(action_id)
            resolve, fixture = read_keychain, None
            if backend.probe is not None:
                resolve = getattr(backend, 'mcp_test_keychain', None)
                fixture = getattr(backend, 'mcp_test_connector', None)
                if fixture is None:
                    resolve = None
            try:
                source = ContentFiles(backend.data_dir).read(item['source'])
                ok = resolve is not None and sync.ready_mcp(backend, item, source) and launch(
                    references.parse(source), resolve=resolve, fixture=fixture, distribution_id=item['id'])
            except (OSError, ValueError, StoreError):
                ok = False
            store.finish_local_action(action_id, 'succeeded' if ok else 'failed')
        saved = store.get_action_invocation(action_id)
        if saved['status'] not in ('succeeded', 'failed'):
            raise APIError(409, 'CONFLICT')
    return status, action_history(_action_view(backend, saved), backend.redaction_values())
