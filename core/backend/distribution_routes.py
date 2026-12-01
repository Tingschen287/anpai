"""Distribution registry, sync and check over the M5 ledger; formats live in core.distribute.

Window-only like every M5 route. Nothing reaches a CLI's files until sync finds
an adapter, a registered root and a safe destination for that cell. Only the
test control registers roots so far; a CLI without one is `unregistered`."""
from pathlib import Path
import uuid

from core.api import APIError
from core.backend.registry import caller, listing, validate
from core.distribute import sync

PENDING = 'pending'  # reported in place of a NULL success hash: the contract wants a string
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
