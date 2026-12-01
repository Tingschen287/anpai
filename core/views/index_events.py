"""Stage index facts during intake; materialize committed work after intake commits.

The caller must invoke ``flush`` after commit and during recovery. Nothing in
this module starts a worker or performs filesystem effects in the transaction.
"""
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import threading

from core.store import StoreError
from core.store.view_events import ViewEvents

_NAMES = {'scorecard.changed': 'scorecard.md', 'project.index.changed': 'INDEX.md',
          'playbook.changed': 'playbooks.md'}
_LINK = re.compile(r'\[[^\]\n]*\]\(([^)\n]+)\)')
_REF = re.compile(r'content/([0-9a-f]{2})/([0-9a-f]{64})\.txt')
_LOCK = threading.RLock()
_HEADER = '<!-- 由安排生成，勿手改 -->\n'


def _unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError('duplicate event field')
        value[key] = item
    return value


def capture(backend, event):
    """Stage one recognized, verifiable source record in the caller's transaction."""
    root = getattr(backend, 'views_exports', None)
    if root is None:
        return False
    source = backend.store.get_event(event['id'])
    try:
        payload = json.loads(backend.intake.files.read(source['raw_ref']), object_pairs_hook=_unique)
        if (not isinstance(payload, dict) or not isinstance(payload.get('kind'), str)
                or payload['kind'] not in _NAMES):
            return False
        record = payload.get('record')
        if (not isinstance(record, str) or not record or len(record) > 4096
                or any(ord(char) < 32 or ord(char) == 127 for char in record)):
            return False
        paths = _LINK.findall(record)
        if not paths:
            return False
        ledger = ViewEvents(backend.store)
        for path in paths:
            match = _REF.fullmatch(path)
            if not match or match[1] != match[2][:2]:
                return False
            ref = {'path': path, 'sha256': match[2]}
            if not ledger.content_exists(ref):
                return False
            backend.intake.files.read(ref)  # Verify the immutable bytes, not merely the row.
    except (ValueError, UnicodeError, RecursionError, StoreError):
        return False
    root = Path(root)
    if not root.is_absolute() or root.is_symlink() or not root.is_dir():
        raise ValueError('index destination must be an existing directory')
    return ledger.stage(source['id'], str(root.resolve(strict=True)), payload['kind'], record, paths)


def _read_target(path):
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
    except FileNotFoundError:
        return None
    with os.fdopen(fd, 'rb') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError('index target must be a regular file')
        return stream.read()


def _write_target(root, name, content):
    target = root / name
    if root.is_symlink() or not root.is_dir():
        raise ValueError('index destination is not a directory')
    if _read_target(target) == content:
        # A previous process may have died after replace but before syncing the directory.
        directory = os.open(root, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0))
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        return False
    fd, temporary = tempfile.mkstemp(prefix='.anpai-view-', dir=root)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
        directory = os.open(root, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0))
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.lexists(temporary):
            os.unlink(temporary)
    return True


def flush(store):
    """Finish staged events in order. Calling this inside a transaction is unsafe."""
    with _LOCK:
        with store._lock:
            if store._conn.in_transaction:
                raise StoreError('CONFLICT', 'index effects must run after event commit')
        ledger = ViewEvents(store)
        processed = 0
        while (item := ledger.pending()) is not None:
            body = (_HEADER + '\n'.join(ledger.records(item)) + '\n').encode('utf-8')
            _write_target(Path(item['destination']), _NAMES[item['kind']], body)
            ledger.finish(item['event_id'])
            processed += 1
        return processed


def references(store, event_id):
    return ViewEvents(store).references(event_id)
