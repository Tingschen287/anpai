"""M5 dispatch for routes already in A2. Missing domains fail closed.

Domain modules export the named entry point with the standard backend handler
signature. Keep HTTP registration here for these operations. Domain handlers
own their validation and authorization. Action handlers must use the action
gate and, for plugin execution, the authenticated plugin host.
"""
from functools import partial
from importlib import import_module

from core.api import APIError

from .registry import caller


_HTTP = {
    'views_routes': ('get_views_board', 'get_views_stop', 'get_views_handoff'),
    'distribution_routes': ('get_distribution', 'post_distribution',
                            'post_distribution_sync', 'get_distribution_check'),
    'lines_routes': ('get_lines', 'post_lines'),
    'memory_read_routes': ('get_memory',),
    'memory_write_routes': ('post_memory',),
}
_WORKSPACE_ACTIONS = frozenset({'initialize', 'mount', 'check'})
_CORE_ACTIONS = {
    'rebuild_views': 'views_routes',
    'start_connector': 'distribution_routes',
    'guarded_tool': 'guarded_actions',
    'set_gate_policy': 'guarded_actions',
    'wrap': 'candidate_actions',
    'memory_preview': 'memory_actions',
    'memory_propose': 'memory_actions',
    'memory_rollback': 'memory_actions',
}
_DECISIONS = {
    'accept_candidate': 'candidate_approval',
    'memory_propose': 'memory_actions',
    'set_gate_policy': 'guarded_actions',
}


def _entry(module, name, *, required):
    qualified = f'{__package__}.{module}'
    try:
        domain = import_module(qualified)
    except ModuleNotFoundError as exc:
        if exc.name != qualified:
            raise
        domain = None
    handler = getattr(domain, name, None)
    if handler is None and required:
        raise APIError(501, 'NOT_IMPLEMENTED')
    return handler


def _http(module, operation, backend, params, query, body, headers):
    if module not in ('memory_read_routes', 'memory_write_routes'):
        caller(headers)
    return _entry(module, operation, required=True)(backend, params, query, body, headers)


OPERATIONS = {op: partial(_http, module, op) for module, operations in _HTTP.items()
              for op in operations}


def action_handler(request, path):
    target, action = request['target'], request['action']
    if target == {'kind': 'plugin', 'plugin_id': 'workspace'} and action in _WORKSPACE_ACTIONS:
        if path != ('workspace', action):
            raise APIError(400, 'INVALID_REQUEST')
        return _entry('workspace_actions', action, required=True)
    if target == {'kind': 'core'} and action in _CORE_ACTIONS:
        return _entry(_CORE_ACTIONS[action], action, required=True)
    return None


def record_event(backend, event, inserted):
    """Record domain work in the intake transaction, once per new Event.

    Plugin and schedule receipt paths can use this same callback after their
    own source checks. Consumers use Event provenance and stage durable work
    here. Filesystem effects belong to their post-commit consumers.
    """
    if not inserted:
        return
    for module in ('views_events', 'lines_events'):
        handler = _entry(module, 'record_event', required=False)
        if handler is not None:
            handler(backend, event)


def answer_handler(action):
    """Resolve a domain answer handler only for the exact stored core target.

    Its input is (backend, answered_decision, kind, checked_action). It runs
    inside proof consumption and must verify the durable proposal binding before
    staging work in the ledger. Effects run after commit.
    """
    if action['target'] == {'kind': 'core'} and action['action'] in _DECISIONS:
        return _entry(_DECISIONS[action['action']], 'record_answer', required=True)
    return None
