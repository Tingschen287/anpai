"""Batched writes into the shared memory area; the journal is the caller's, written after each file.

The disk is what the journal describes: a file is replaced atomically first and journaled
second. A crash between the two leaves a file the journal does not list; `verify` reports
that state and `undo` removes the file only while its bytes still match the approved
content. Rollback restores this batch alone: a file that pre-existed the batch, a path
another batch owns through the index, or a file changed since is kept and reported.
"""
import hashlib
import os
import stat
import tempfile
from pathlib import Path, PurePosixPath

from .preview import TARGET

TEMP_PREFIX = '.anpai-memory-'
AFTER_WRITE = 'memory_after_first_write'
# Directories a batch may create files in: the shared memory area and the two
# knowledge proposal directories. Only the first is the readable memory index.
AREAS = ('03.knowledge/memory', '03.knowledge/lessons', '03.knowledge/runbooks')


class Interrupted(Exception):
    """The writer stopped after a file replace and before its journal entry."""


class BatchError(Exception):
    """A conflict with the disk or the workspace; `code` is the StoreError code to answer with."""

    def __init__(self, detail, code='CONFLICT'):
        super().__init__(detail)
        self.code, self.detail = code, detail


def digest(content):
    return hashlib.sha256(content).hexdigest()


def _relative(relative):
    if not isinstance(relative, str):
        raise BatchError(f'not a knowledge path: {relative!r}')
    path = PurePosixPath(relative)
    if path.is_absolute() or path.as_posix() != relative or '\\' in relative or '\0' in relative:
        raise BatchError(f'not a knowledge path: {relative!r}')
    return path


def _directory(path):
    if len(path.parts) != 3 or '/'.join(path.parts[:2]) not in AREAS or path.name in ('', '.', '..'):
        raise BatchError(f'not a knowledge path: {path.as_posix()!r}')
    return path.parts[:2]


def area(workspace, *, create=False, path=None):
    """`<workspace>/03.knowledge/<area>` with no symlink on the way; created only on request.

    Without `path` this is the shared memory area. With an allowlisted knowledge `path`
    it is that path's own directory, so a batch never writes beside another area."""
    root = Path(workspace)
    if not root.is_absolute():
        raise BatchError('workspace must be an absolute path')
    parts = PurePosixPath(TARGET).parts if path is None else _directory(_relative(path))
    chain = [root, *(root.joinpath(*parts[:count]) for count in range(1, len(parts) + 1))]
    for part in chain:
        if part.is_symlink():
            raise BatchError('shared area traverses a symlink: ' + part.name)
    if create:
        if not root.is_dir():
            raise BatchError('workspace is not a directory')
        for part in chain[1:]:
            part.mkdir(exist_ok=True)
    return chain[-1]


def target(folder, relative):
    """The absolute path of one entry: `<area>/<name>`, where `<area>` is `folder`'s own allowlisted directory."""
    path = _relative(relative)
    _directory(path)
    if folder.name != path.parts[1] or folder.parent.name != '03.knowledge':
        raise BatchError(f'not a path in this knowledge directory: {relative!r}')
    return folder / path.name


def inspect(folder, relative):
    """The entry on disk now: `{existed, sha256, mode}`; anything but a regular file conflicts."""
    path = target(folder, relative)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return {'existed': False, 'sha256': None, 'mode': None, 'dev': None, 'ino': None}
    if not stat.S_ISREG(info.st_mode):
        raise BatchError(f'not a regular file: {relative}')
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    with os.fdopen(fd, 'rb') as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or (info.st_dev, info.st_ino) != (opened.st_dev, opened.st_ino):
            raise BatchError(f'file changed while checking: {relative}')
        return {'existed': True, 'sha256': digest(stream.read()), 'mode': stat.S_IMODE(opened.st_mode),
                'dev': opened.st_dev, 'ino': opened.st_ino}


def _sync(folder):
    fd = os.open(folder, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_one(path, batch_id, seq, content, intent):
    """Create without replacing another file; record its identity before the directory change."""
    temporary = path.parent / f'{TEMP_PREFIX}{batch_id}-{seq}'
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o666)
    original = os.fstat(fd)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
            info = os.fstat(stream.fileno())
            intent(info.st_dev, info.st_ino)
        try:
            os.link(temporary, path, follow_symlinks=False)
        except FileExistsError:
            raise BatchError(f'{path.name}: appeared after approval') from None
        _sync(path.parent)
        return info.st_dev, info.st_ino
    finally:
        if os.path.lexists(temporary):
            current = _snapshot_file(temporary)
            if (current['dev'], current['ino']) != (original.st_dev, original.st_ino):
                raise BatchError(f'{temporary.name}: temporary ownership changed')
            remove_one(temporary, current)


def _snapshot_file(path):
    """Capture an opened regular file's identity and bytes, refusing unstable reads."""
    try:
        before = path.lstat()
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
        with os.fdopen(fd, 'rb') as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode) or (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino):
                raise BatchError(f'{path.name}: file changed while checking')
            sha256 = digest(stream.read())
            after = os.fstat(stream.fileno())
            if (opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                raise BatchError(f'{path.name}: file changed while checking')
            return {'dev': opened.st_dev, 'ino': opened.st_ino, 'sha256': sha256}
    except OSError as error:
        raise BatchError(f'{path.name}: file cannot be checked') from error


def remove_one(path, expected):
    """Detach a verified file into a private directory before its final identity/hash check.

    An editor may replace the public name at any time. Never unlink that name after
    checking it: only the detached, rechecked inode is removed. If verification fails,
    restore without overwriting another save; otherwise leave the detached file in place.
    """
    wanted = {key: expected[key] for key in ('dev', 'ino', 'sha256')}
    if _snapshot_file(path) != wanted:
        raise BatchError(f'{path.name}: file changed before removal')
    staging = Path(tempfile.mkdtemp(prefix='.anpai-remove-', dir=path.parent))
    parked = staging / path.name
    try:
        _sync(path.parent)
        os.rename(path, parked)
        try:
            _sync(staging)
            _sync(path.parent)
            if _snapshot_file(parked) != wanted or os.path.lexists(path):
                raise BatchError(f'{path.name}: file changed before removal')
            parked.unlink()
            if os.path.lexists(path):
                raise BatchError(f'{path.name}: file appeared during removal')
        except BaseException:
            if os.path.lexists(parked):
                try:
                    os.link(parked, path, follow_symlinks=False)
                except OSError:
                    # Another save occupies the name: preserve both copies, including the
                    # parked one, and leave the directory for manual recovery.
                    pass
                else:
                    parked.unlink()
            raise
    finally:
        try:
            staging.rmdir()
        except OSError:
            pass
        _sync(path.parent)


def cleanup(folder, batch_id, items):
    """Remove only temporaries whose recorded identity proves they belong to this batch."""
    # An interrupted detach may hold the only link to a file. Never treat its
    # original name as absent and finalize the ledger while that file is parked.
    for staging in folder.glob('.anpai-remove-*'):
        try:
            if staging.is_symlink() or not staging.is_dir() or any(staging.iterdir()):
                raise BatchError(f'{staging.name}: interrupted removal requires inspection')
        except OSError as error:
            raise BatchError(f'{staging.name}: interrupted removal requires inspection') from error
    removed = []
    identities = {f'{TEMP_PREFIX}{batch_id}-{item["seq"]}': (item['intent_dev'], item['intent_ino'])
                  for item in items}
    pending = []
    for path in sorted(folder.glob(f'{TEMP_PREFIX}{batch_id}-*')):
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or path.name not in identities
                or identities[path.name] != (info.st_dev, info.st_ino)):
            raise BatchError(f'unverified temporary file requires inspection: {path.name}')
        pending.append((path, _snapshot_file(path)))
    for path, observed in pending:
        if (observed['dev'], observed['ino']) != identities[path.name]:
            raise BatchError(f'unverified temporary file requires inspection: {path.name}')
        remove_one(path, observed)
        removed.append(path.name)
    if removed:
        _sync(folder)
    return removed


def write_all(folder, batch_id, items, journal, load, checkpoint=lambda name: None):
    """Replace every item in `seq` order, journaling each one after its replace.

    `load(item)` returns the approved bytes. `checkpoint(name)` runs after a replace and
    before its journal entry; an `Interrupted` from it propagates with the batch still
    `writing`, exactly where a crash leaves a half-written batch.
    """
    if not batch_id or any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-' for c in batch_id):
        raise BatchError('invalid batch id')
    cleanup(folder, batch_id, items)
    for item in items:
        current = inspect(folder, item['path'])
        if item['existed'] and current['existed'] and current['sha256'] == item['prior_sha256'] == item['sha256']:
            journal.written(batch_id, item['seq'])  # keep the existing file and its existing index owner
            continue
        if current['existed'] or item['existed']:
            raise BatchError(f'{item["path"]}: changed since approval')
        content = load(item)
        if digest(content) != item['sha256']:
            raise BatchError(f'{item["path"]}: approved content is unavailable')
        identity = write_one(target(folder, item['path']), batch_id, item['seq'], content,
                             lambda dev, ino: journal.intent(batch_id, item['seq'], dev, ino))
        current = inspect(folder, item['path'])
        if not current['existed'] or (current['dev'], current['ino']) != identity or current['sha256'] != item['sha256']:
            raise BatchError(f'{item["path"]}: file changed while writing')
        checkpoint(AFTER_WRITE)
        journal.written(batch_id, item['seq'])


def verify(folder, items):
    """The journal against the disk, item by item; `on_disk` and `matches` tell a half-written batch apart."""
    result = []
    for item in items:
        current = inspect(folder, item['path'])
        result.append({**{key: item[key] for key in ('seq', 'path', 'sha256', 'state', 'existed')},
                       'on_disk': current['existed'],
                       'matches': current['existed'] and current['sha256'] == item['sha256'],
                       'owned': current['existed'] and not item['existed'] and
                                (current['dev'], current['ino']) == (item['intent_dev'], item['intent_ino'])})
    return result


def undo(folder, batch_id, items, journal, *, index_owner=None):
    """Remove this batch's files; the caller releases the journal afterwards.

    A file goes only when its bytes and inode prove this batch created it. A foreign
    index must also have a confirmed workspace: a different workspace cannot own this
    file, while conflicting ownership within the same workspace needs inspection.
    """
    report, removals = [], []
    for item in items:
        current = inspect(folder, item['path'])
        row = journal.index_row(item['path'])
        foreign = row is not None and row['batch_id'] != batch_id
        if foreign:
            if index_owner is None:
                raise BatchError(f'{item["path"]}: index workspace requires inspection')
            owner = index_owner(row)
            if owner == folder.parents[1] and current['existed'] and not item['existed']:
                raise BatchError(f'{item["path"]}: conflicting ownership in the same workspace')
        if not current['existed']:
            action = 'absent'
        elif item['existed']:
            action = 'kept_existing'
        elif (current['sha256'] != item['sha256'] or item['intent_ino'] is None
              or (current['dev'], current['ino']) != (item['intent_dev'], item['intent_ino'])):
            raise BatchError(f'{item["path"]}: file ownership or contents require inspection')
        else:
            action = 'removed'
            removals.append((target(folder, item['path']), current))
        report.append({'seq': item['seq'], 'path': item['path'], 'action': action, 'on_disk': current['existed'],
                       'matches': current['existed'] and current['sha256'] == item['sha256']})
    temp_removed = cleanup(folder, batch_id, items)
    for path, observed in removals:
        remove_one(path, observed)
    return {'items': report, 'temp_removed': temp_removed}
