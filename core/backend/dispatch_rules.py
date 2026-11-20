"""Owner settings for the legacy role routing and rule formats."""
import re
from dataclasses import replace

from core.api import APIError
from core.dispatch import PolicyError, import_legacy

from .registry import caller
from .tasks import header

ROLE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}')
ROLE_FIELDS = {'primary', 'executors', 'overflow', 'strategy', 'capability_tier', '_用途'}


def candidate_names(config):
    for role in config['roles'].values():
        yield from role.get('primary', role.get('executors', []))
        yield from role.get('overflow', [])
    for rule in config['rules']:
        for action in ('prefer', 'demote', 'disable'):
            yield from rule.get(action, [])


def settings(config, executors, *, allow_unavailable=False):
    if allow_unavailable:
        # Definitions were validated when the owner saved the table. At runtime
        # retain the ordering and rule references even if a definition fails to load.
        known = {**dict.fromkeys(candidate_names(config), {'model': 'unavailable'}), **executors}
    else:
        known = executors
    policy = import_legacy({'roles': config['roles'], 'executors': known}, {'rules': config['rules']})
    return replace(policy, executors=executors) if allow_unavailable else policy


def read(backend, params, query, body, headers):
    caller(headers)
    return 200, backend.dispatch_ledger.rules()


def save(backend, params, query, body, headers):
    caller(headers)
    fence = re.fullmatch(r'"(0|[1-9][0-9]{0,17})"', header(headers, 'If-Match') or '')
    if not fence or not isinstance(body, dict) or set(body) != {'roles', 'rules'} or not isinstance(body['roles'], dict):
        raise APIError(400, 'INVALID_REQUEST')
    for name, config in body['roles'].items():
        if (not ROLE.fullmatch(name) or not isinstance(config, dict) or config.keys() - ROLE_FIELDS
                or {'primary', 'executors'} <= config.keys()
                or not any(key in config for key in ('primary', 'executors'))
                or config.get('capability_tier') not in (None, 'frontier', 'balanced', 'economy')
                or '_用途' in config and not isinstance(config['_用途'], str)):
            raise APIError(400, 'INVALID_REQUEST', '分工表中的角色设置无效。')
    revision = int(fence[1])

    def commit():
        from .dispatching import _candidates
        if backend.dispatch_ledger.rules()['revision'] != revision:
            raise APIError(409, 'CONFLICT')
        _, executors = _candidates(backend, {}, None, role=True)
        try:
            settings(body, executors)
        except PolicyError:
            raise APIError(400, 'INVALID_REQUEST', '分工表规则无效。请检查候选、规则 ID、日期和动作。') from None
        return 200, backend.dispatch_ledger.save_rules(revision, body)

    return backend.once('put_dispatch_rules', params, headers, {'settings': body, 'revision': revision}, commit)[:2]


OPERATIONS = {'get_dispatch_rules': read, 'put_dispatch_rules': save}
