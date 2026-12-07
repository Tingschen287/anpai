"""Resolve the selected workspace and durable origins of memory operations."""
import json
from datetime import datetime
import stat
from pathlib import Path

from core.backend.briefs import workspace as session_workspace
from core.store.workspace_checks import selected_path
from core.store.memory_batch import MemoryBatches


def root(backend):
    selected = selected_path(backend.store)
    return Path(selected).resolve() if selected is not None else session_workspace(backend)


def capture(path, *, missing_ok=False):
    """Capture a canonical directory and its filesystem identity without creating it."""
    from .batch import BatchError

    try:
        path = Path(path).resolve(strict=not missing_ok)
        try:
            info = path.stat(follow_symlinks=False)
        except FileNotFoundError:
            if not missing_ok:
                raise
            return {'path': str(path), 'dev': None, 'ino': None}
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError('not a directory')
        return {'path': str(path), 'dev': info.st_dev, 'ino': info.st_ino}
    except (OSError, RuntimeError, ValueError, TypeError):
        raise BatchError('workspace origin is unavailable') from None


def require(origin):
    """Never adopt a new directory that happens to occupy an old workspace path."""
    from .batch import BatchError

    if not isinstance(origin, dict) or origin.get('dev') is None or origin.get('ino') is None:
        raise BatchError('workspace origin cannot be confirmed')
    current = capture(origin.get('path'))
    if current != origin:
        raise BatchError('workspace origin changed')
    return Path(origin['path'])


def _candidates(backend, batch):
    """Only a workspace selected before staging is durable evidence of a legacy origin."""
    with backend.store._lock:
        row = backend.store._conn.execute("""SELECT action,arguments FROM action_invocations
            WHERE principal='local' AND target_kind='plugin' AND plugin_id='workspace'
                AND action IN ('initialize','mount') AND status='succeeded' AND created_at<=?
            ORDER BY rowid DESC LIMIT 1""", (batch['created_at'],)).fetchone()
    if row is None:
        return []  # An old session fallback was never recorded, so it cannot prove an origin.
    try:
        args = json.loads(row['arguments'])
        if row['action'] == 'mount' or args.get('enabled') is True:
            return [args['path']]
    except (ValueError, TypeError, KeyError):
        pass
    return []


def batch_root(backend, batch):
    """Use a recorded origin, or infer a legacy one only from a unique owned inode and hash."""
    from .batch import BatchError, area, inspect, target

    journal = MemoryBatches(backend.store)
    origin = journal.origin('batch', batch['id'])
    if origin is not None:
        return require(origin)
    matches = {}
    for path in _candidates(backend, batch):
        try:
            candidate = capture(path)
            folder_root = require(candidate)
            for item in batch['items']:
                if item['existed'] or item['intent_dev'] is None or item['intent_ino'] is None:
                    continue
                folder = area(folder_root, path=item['path'])
                current = inspect(folder, item['path'])
                if (current['existed'] and current['sha256'] == item['sha256']
                        and (current['dev'], current['ino']) == (item['intent_dev'], item['intent_ino'])):
                    info = target(folder, item['path']).stat(follow_symlinks=False)
                    evidence_time = batch['updated_at']
                    if batch['state'] == 'writing' and item['state'] == 'written':
                        index = journal.index_row(item['path'])
                        if (index is not None and index['batch_id'] == batch['id']
                                and index['sha256'] == item['sha256'] and index['item_id'] == item['item_id']
                                and index['preview_id'] == batch['preview_id'] and index['kind'] == item['kind']):
                            evidence_time = index['registered_at']
                    finished = datetime.fromisoformat(evidence_time.replace('Z', '+00:00')).timestamp()
                    # A later move or a second hard link cannot establish the original directory.
                    if info.st_nlink == 1 and info.st_ctime <= finished:
                        matches[candidate['path']] = candidate
                        break
        except (BatchError, OSError, ValueError, TypeError, KeyError):
            continue
    if len(matches) != 1:
        raise BatchError('workspace origin cannot be confirmed')
    origin = next(iter(matches.values()))
    journal.bind_origin('batch', batch['id'], origin)
    return require(origin)
