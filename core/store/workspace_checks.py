"""Select the workspace from the latest locally completed setup action."""
import json


def selected_path(store):
    with store._lock:
        row = store._conn.execute("""
            SELECT action, arguments FROM action_invocations
            WHERE principal='local' AND target_kind='plugin' AND plugin_id='workspace'
                AND action IN ('initialize', 'mount') AND status='succeeded'
            ORDER BY rowid DESC LIMIT 1
        """).fetchone()
    if row is None:
        return None
    arguments = json.loads(row['arguments'])
    if row['action'] == 'mount' or arguments.get('enabled') is True:
        return arguments['path']
    return None
