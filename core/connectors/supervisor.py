"""Load the service whitelist and the native connector requirements."""
import json
from functools import lru_cache
from pathlib import Path

WORKSPACE_READ_TOOLS = {'read_file': 'workspace_read_file', 'list_dir': 'workspace_list_dir'}
WORKSPACE_READ_OPERATIONS = frozenset(WORKSPACE_READ_TOOLS.values())
WORKSPACE_READ_ENV = 'ANPAI_SUPERVISOR_WORKSPACE_READ'

# Config can narrow these service capabilities, including through an adapter's
# proven subset. It cannot register a new operation or certify a native adapter.
MAX_OPERATIONS = {
    'conversation': frozenset(),
    'decision': frozenset({'post_decisions'}),
    'task': frozenset({'post_tasks', 'patch_tasks_id'}),
    'dispatch': frozenset({'post_task_dispatch', 'post_runs'}),
    'workspace_read': WORKSPACE_READ_OPERATIONS,
    'ledger_read_once': frozenset({
        'get_status', 'get_decisions', 'get_tasks', 'get_tasks_id', 'get_runs_id',
        'get_v1_tasks_id_runs', 'get_task_projection', 'get_task_dispatch_blocks', 'get_inbox_items',
    }),
}
TOOL_OPERATIONS = (frozenset({'get_status', 'post_decisions', 'post_tasks', 'patch_tasks_id', 'post_task_dispatch'})
                   | WORKSPACE_READ_OPERATIONS)


@lru_cache(maxsize=1)
def configuration():
    try:
        raw = json.loads(Path(__file__).with_name('supervisor.json').read_text(encoding='utf-8'))
        if set(raw) != {'version', 'capabilities', 'tools', 'connectors'} or raw['version'] != 1:
            raise ValueError
        capabilities, tools, connectors = raw['capabilities'], raw['tools'], raw['connectors']
        if (not isinstance(capabilities, dict) or not capabilities.keys() <= MAX_OPERATIONS.keys()
                or any(not isinstance(ops, list) or not set(ops) <= MAX_OPERATIONS[cap]
                       for cap, ops in capabilities.items())
                or not isinstance(tools, dict) or not set(tools.values()) <= TOOL_OPERATIONS
                or not isinstance(connectors, dict)
                or set(connectors) != {'claude-code', 'codex', 'acp', 'grok', 'opencode', 'antigravity'}):
            raise ValueError
        for item in connectors.values():
            if (not isinstance(item, dict) or set(item) != {'reason', 'mapping'}
                    or not isinstance(item['reason'], str) or not item['reason']
                    or not isinstance(item['mapping'], dict)):
                raise ValueError
        return {**raw, 'capabilities': {cap: frozenset(ops) for cap, ops in capabilities.items()}}
    except (OSError, ValueError, TypeError, KeyError):
        return None
