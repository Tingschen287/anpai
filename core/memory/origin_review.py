"""Human review of a legacy memory origin through existing workspace Decisions."""
import hashlib
import json
import uuid

from core.store import StoreError
from core.store.memory_batch import MemoryBatches, entry_id
from core.store.workspace_checks import selected_path

from .batch import BatchError, area, inspect
from .read import pending_in_workspace
from .workspace import capture, require, root as workspace

PREFIX = 'memory-origin-v1:'
ISSUE = 'memory_origin_unverified'
CONFIRM = '确认归属本工作空间'
LATER = '稍后处理'


def _evidence(backend, path, row):
    """Capture immutable evidence; a batch can be bound only when all its files agree."""
    journal = MemoryBatches(backend.store)
    try:
        origin = capture(path)
        require(origin)
        if workspace(backend) != require(origin):
            return None
        current = inspect(area(require(origin)), row['path'])
        if not current['existed'] or current['sha256'] != row['sha256']:
            return None
        if row['id'] != entry_id(row['path']):
            return None
        owner_type = 'batch' if row['batch_id'] is not None else 'index'
        owner_id = row['batch_id'] or row['path']
        if journal.origin(owner_type, owner_id) is not None:
            return None
        files = []
        if owner_type == 'batch':
            batch = journal.get(owner_id)
            if batch['state'] not in ('done', 'unknown', 'failed'):
                return None
            matching = [item for item in batch['items'] if item['path'] == row['path']]
            if (len(matching) != 1 or row['preview_id'] != batch['preview_id']
                    or row['item_id'] != matching[0]['item_id'] or row['kind'] != matching[0]['kind']
                    or row['sha256'] != matching[0]['sha256']):
                return None
            for item in batch['items']:
                found = inspect(area(require(origin), path=item['path']), item['path'])
                if not found['existed']:
                    if item['state'] == 'written' or batch['state'] == 'done':
                        return None
                elif found['sha256'] != item['sha256']:
                    return None
                elif not item['existed'] and (item['intent_dev'] is None or item['intent_ino'] is None
                        or (found['dev'], found['ino']) != (item['intent_dev'], item['intent_ino'])):
                    return None
                files.append({'item': item, 'current': found})
        else:
            if row['item_id'] is not None or row['preview_id'] is not None:
                return None
            files.append({'current': current})
        return {'origin': origin, 'owner_type': owner_type, 'owner_id': owner_id,
                'index': row, 'files': files}
    except (BatchError, StoreError, OSError, ValueError, TypeError, KeyError):
        return None


def _fingerprint(evidence):
    raw = json.dumps(evidence, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def issues(backend):
    return [{'code': ISSUE, 'path': row['path']} for row in pending_in_workspace(backend)]


def ensure_decisions(backend, path, project):
    """Create at most one open review for each unchanged file and workspace evidence."""
    from core.backend.decisions import _redaction_values, create_decision
    from core.backend.events import atomic
    from core.backend.redact import redact

    store, results = backend.store, []
    with atomic(store):
        seen = set()
        for row in pending_in_workspace(backend):
            owner = ('batch', row['batch_id']) if row['batch_id'] is not None else ('index', row['path'])
            if owner in seen:
                continue
            seen.add(owner)
            evidence = _evidence(backend, path, row)
            if evidence is None:
                continue
            prefix = PREFIX + _fingerprint(evidence) + ':'
            existing = next((record for record in store.m5.list_workspace_checks(path=path)
                if record['event_key'] and record['event_key'].startswith(prefix)
                and record['decision_id'] and store.get_decision(record['decision_id'])['state'] == 'open'), None)
            if existing is not None:
                results.append(existing['decision_id'])
                continue
            descriptions = ([f"{file['item']['path']}（{file['item']['sha256']}）" for file in evidence['files']]
                            if owner[0] == 'batch' else [f"{row['path']}（{row['sha256']}）"])
            context = (f"记忆归属待核对：{'、'.join(descriptions)}；工作空间 {path}。"
                       '请核对原始来源后确认这些文件属于此工作空间。')
            # Actionless Decisions are not re-redacted by decision_history.
            # Do not persist or solicit approval for hidden review evidence.
            if redact(context, secrets=_redaction_values(backend)) != context:
                continue
            decision = create_decision(backend, context, [CONFIRM, LATER], LATER, project=project)
            check_id = 'check-' + uuid.uuid4().hex
            store.m5.record_workspace_check(check_id, path, False, [{'code': ISSUE, 'path': row['path']}],
                event_key=prefix + uuid.uuid4().hex, decision_id=decision['id'])
            results.append(decision['id'])
    return results


def answer(backend, decision):
    """Bind only a genuine health Decision after its signed human answer and recheck."""
    records = [record for record in backend.store.m5.list_workspace_checks()
               if record['decision_id'] == decision['id'] and record['event_key']
               and record['event_key'].startswith(PREFIX)]
    if not records:
        return
    if len(records) != 1 or decision['action'] is not None:
        raise StoreError('CONFLICT', 'memory origin review is inconsistent')
    if decision['answer'] != CONFIRM:
        return
    from core.backend.decisions import _redaction_values
    from core.backend.redact import redact
    if redact(decision['context'], secrets=_redaction_values(backend)) != decision['context']:
        raise StoreError('CONFLICT', 'memory origin evidence cannot be shown safely')
    record = records[0]
    selected = selected_path(backend.store)
    if ((selected if selected is not None else str(workspace(backend))) != record['path']
            or len(record['issues']) != 1):
        raise StoreError('CONFLICT', 'workspace changed during memory origin review')
    issue = record['issues'][0]
    if issue.get('code') != ISSUE:
        raise StoreError('CONFLICT', 'memory origin issue changed')
    journal = MemoryBatches(backend.store)
    row = journal.index_row(issue.get('path'))
    evidence = None if row is None else _evidence(backend, record['path'], row)
    expected = record['event_key'][len(PREFIX):].split(':', 1)[0]
    if evidence is None or _fingerprint(evidence) != expected:
        raise StoreError('CONFLICT', 'memory origin evidence changed')
    journal.bind_origin(evidence['owner_type'], evidence['owner_id'], evidence['origin'])
    try:
        require(evidence['origin'])
    except BatchError:
        raise StoreError('CONFLICT', 'workspace changed during memory origin review') from None
