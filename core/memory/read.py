"""Read only verified, indexed shared-memory files from the configured workspace."""
from contextlib import ExitStack
import hashlib
import logging
import os
import stat

from core.api import APIError
from core.store.memory_batch import MemoryBatches

from .batch import BatchError, area, inspect, target
from .workspace import batch_root, require, root as workspace

MAX_ENTRY = 4 * 1024 * 1024


def partition(backend):
    """Separate confirmed current-space entries from legacy entries awaiting verification."""
    journal = MemoryBatches(backend.store)
    entries, states = journal.index_entries(), {}
    result, unverified = [], []
    for row in entries:
        batch = row['batch_id']
        if batch is not None:
            if batch not in states:
                record = journal.get(batch)
                if record['state'] != 'done':
                    # An interrupted legacy batch remains unreadable, but its
                    # indexed files must not disappear from the owner's review.
                    states[batch] = (None if record['state'] in ('unknown', 'failed')
                                     and journal.origin('batch', batch) is None else False)
                else:
                    selected = workspace(backend)
                    origin = journal.origin('batch', batch)
                    if origin is not None and origin['path'] != str(selected):
                        states[batch] = False
                    else:
                        try:
                            states[batch] = batch_root(backend, record) == selected
                        except (BatchError, OSError, ValueError):
                            if origin is not None:
                                raise APIError(409, 'CONFLICT', '共享记忆的工作空间无法确认。') from None
                            states[batch] = None
            if states[batch] is None:
                unverified.append(row)
                continue
            if not states[batch]:
                continue
        else:
            origin = journal.origin('index', row['path'])
            if origin is None:
                unverified.append(row)
                continue
            if origin['path'] != str(workspace(backend)):
                continue
            try:
                require(origin)
            except (BatchError, OSError, ValueError):
                raise APIError(409, 'CONFLICT', '共享记忆的工作空间无法确认。') from None
        result.append(row)
    return result, unverified


def visible(backend):
    """Expose only confirmed entries; flag the separately retained unverified count."""
    result, unverified = partition(backend)
    if unverified:
        logging.getLogger(__name__).warning('shared memory has %d legacy entries awaiting workspace verification',
                                            len(unverified))
    return result


def pending_in_workspace(backend):
    """Find unverified index entries whose bytes are present in the selected workspace.

    This is a window-only diagnostic. It never authorizes reading the indexed body.
    """
    _, pending = partition(backend)
    try:
        folder = area(workspace(backend))
    except (BatchError, OSError, ValueError):
        return []
    result = []
    for row in pending:
        try:
            current = inspect(folder, row['path'])
        except (BatchError, OSError, ValueError):
            continue
        if current['existed'] and current['sha256'] == row['sha256']:
            result.append(row)
    return result


def pending_view(row):
    """Explain an unverified entry without making it a readable shared entry."""
    sha = row['sha256']
    return {'id': row['id'], 'content_ref': {'path': f'content/{sha[:2]}/{sha}.txt', 'sha256': sha},
            'origin_status': 'pending_review', 'origin_reason': '归属待核对：旧索引缺少可验证的工作空间归属记录，文件与索引已保留，暂不能在产品中确认归属。'}


def _report(backend, session_id, stage, memory_id):
    probe = getattr(backend, 'memory_access_probe', None)
    if probe is not None and session_id is not None:
        probe(session_id, stage, memory_id)


def read(backend, row, *, session_id=None):
    """Pin each directory and verify the indexed file and content ref without following symlinks."""
    from core.backend.events import rows

    try:
        root = workspace(backend)
        journal = MemoryBatches(backend.store)
        if row['batch_id'] is not None:
            original = batch_root(backend, journal.get(row['batch_id']))
        else:
            original = require(journal.origin('index', row['path']))
        if original != root:
            raise ValueError('entry belongs to another workspace')
        folder = area(root)
        filename = target(folder, row['path']).name
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        with ExitStack() as stack:
            directory = os.open(root, flags)
            stack.callback(os.close, directory)
            for part in ('03.knowledge', 'memory'):
                directory = os.open(part, flags, dir_fd=directory)
                stack.callback(os.close, directory)
            _report(backend, session_id, 'mounts', row['id'])
            fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            source = stack.enter_context(os.fdopen(fd, 'rb'))
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                raise ValueError('not a regular file')
            data = source.read(MAX_ENTRY + 1)
        if len(data) > MAX_ENTRY or hashlib.sha256(data).hexdigest() != row['sha256']:
            raise ValueError('shared entry differs from its index')
        text = data.decode('utf-8')
        # The visible shared index authorizes this read independent of its creator.
        # Require the registered reference to match the verified file digest.
        objects = rows(backend.store, 'SELECT path FROM content_objects WHERE sha256=?', row['sha256'])
        if len(objects) != 1:
            raise ValueError('shared entry has no content object')
        digest = row['sha256']
        if objects[0]['path'] != f'content/{digest[:2]}/{digest}.txt':
            raise ValueError('shared entry has an invalid content reference')
        ref = {'path': objects[0]['path'], 'sha256': digest}
        _report(backend, session_id, 'reads', row['id'])
        return {'id': row['id'], 'content_ref': ref}, text
    except (BatchError, OSError, UnicodeError, ValueError):
        raise APIError(409, 'CONFLICT', '共享记忆与索引不一致。') from None


def session_context(backend, session, text, memory_id):
    """Assemble one explicitly requested entry only for an authorized normal session."""
    from core.backend.events import atomic

    with atomic(backend.store):
        session = backend.store.get_session(session['id'])
        if session['origin'] == 'event' or session['state'] in ('ended', 'unknown'):
            return text
        bot = backend.store.get_bot(session['bot_id'])
        locked = backend.store._session_bot_definition(session, bot)
        if locked.get('trust') != 'owner' or bot['definition'].get('trust') != 'owner':
            return text
        row = next((item for item in visible(backend) if item['id'] == memory_id), None)
        if row is None:
            raise APIError(404, 'NOT_FOUND')
        item, content = read(backend, row, session_id=session['id'])
        result = f"[共享记忆 {item['id']}]\n{content}\n\n{text}"
        _report(backend, session['id'], 'context_hits', item['id'])
        return result
