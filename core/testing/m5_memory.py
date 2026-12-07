"""Optional test-control adapter: memory batch faults, synthetic index entries and observers."""
import hashlib
import threading
from pathlib import Path

from core.api import APIError
from core.backend.memory_actions import load_preview
from core.backend.registry import LOCAL
from core.backend.sessions import save_text
from core.memory import KINDS
from core.memory.batch import AFTER_WRITE, Interrupted, area, verify
from core.memory.workspace import batch_root, capture, root as workspace
from core.store import StoreError
from core.store.memory_batch import MemoryBatches

CHECKPOINTS = (AFTER_WRITE,)


def install(control):
    faults = Faults()
    control.commands['fault'] = lambda _root, *, name, hits=1: faults.arm(name, hits)
    control.commands['index_existing'] = lambda root, *, paths: index_existing(control, root, paths)
    control.observers['faults'] = faults.observe
    control.observers['batches'] = lambda _root, **filters: batches(control, **filters)
    control.observers['migration_excluded'] = lambda _root: migration_excluded(control)
    control.idle_checks.append(
        lambda: (writer := getattr(control.backend, 'memory_writer', None)) is None or writer.idle())
    control.backend.memory_checkpoint = faults.reached


class Faults:
    """Armed checkpoints of the batch writer; the product calls `reached` after a file replace."""

    def __init__(self):
        self.lock = threading.Lock()
        self.hits, self.armed = {}, {}

    def arm(self, name, hits):
        with self.lock:
            if name not in CHECKPOINTS or type(hits) is not int or hits < 1:
                raise ValueError('unsupported memory fault name or hit count')
            self.armed[name] = hits
            return {'name': name, 'armed': hits}

    def reached(self, name):
        with self.lock:
            remaining = self.armed.get(name)
            if remaining is None:
                return
            if remaining == 1:
                del self.armed[name]
                self.hits[name] = self.hits.get(name, 0) + 1
                raise Interrupted(name)
            self.armed[name] = remaining - 1

    def observe(self, _root, *, name=None):
        with self.lock:
            if name is not None:
                if name not in CHECKPOINTS:
                    raise ValueError('unsupported memory fault name')
                return [{'hits': self.hits.get(name, 0)}]
            return [{'name': key, 'hits': self.hits[key]} for key in sorted(self.hits)]


def index_existing(control, root, paths):
    """Files the shared area already holds become index entries through the product's own registration."""
    backend = control.backend
    folder = area(workspace(backend))
    if not isinstance(paths, list) or not paths:
        raise ValueError('index_existing needs a nonempty list of paths')
    registered = []
    for value in paths:
        path = _inside(root, backend.data_dir, value)
        if path.is_symlink() or not path.is_file() or path.parent.resolve() != folder:
            raise ValueError('index_existing accepts regular files directly inside the shared area')
        content = path.read_bytes()
        relative = path.relative_to(folder.parents[1]).as_posix()
        try:
            ref = save_text(backend, content.decode('utf-8'), LOCAL)
        except UnicodeDecodeError:
            raise ValueError('index_existing accepts UTF-8 text') from None
        if ref['sha256'] != hashlib.sha256(content).hexdigest():
            raise ValueError('index_existing accepts text the content filter leaves unchanged')
        MemoryBatches(backend.store).register(relative, sha256=ref['sha256'], kind='existing',
                                              origin=capture(workspace(backend)))
        registered.append(relative)
    return {'registered': registered}


def _inside(root, data_dir, value):
    """An absolute file path under the fixture root, apart from the data directory, through directories only."""
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise ValueError('paths must be absolute paths within fixture_root')
    path = Path(value)
    if path.is_relative_to('/tmp'):  # macOS exposes /tmp as an alias of /private/tmp
        path = Path('/tmp').resolve() / path.relative_to('/tmp')
    for part in (path, *path.parents):
        if part == root:
            break
        if part.is_symlink() or (part != path and part.exists() and not part.is_dir()):
            raise ValueError('paths must traverse only directories without symlinks')
    if (not path.is_relative_to(root) or path.is_relative_to(data_dir) or data_dir.is_relative_to(path)):
        raise ValueError('paths must be inside fixture_root and separate from data_dir')
    return path


def batches(control, *, id=None, decision_id=None):
    """Durable batches with each item's journal state against the disk; filters `id` or `decision_id`."""
    journal = MemoryBatches(control.backend.store)
    if id is not None:
        try:
            found = [journal.get(id)]
        except StoreError as error:
            if error.code != 'NOT_FOUND':
                raise
            found = []
    elif decision_id is not None:
        found = journal.by_decision(decision_id)
    else:
        found = journal.list()
    result = []
    for row in found:
        items = row['items'] if 'items' in row else journal.items(row['id'])
        # Each batch is verified against its own knowledge directory: the memory area or a proposal's.
        folder = area(batch_root(control.backend, {**row, 'items': items}), path=items[0]['path'])
        result.append({**{key: row[key] for key in ('id', 'decision_id', 'preview_id', 'state', 'auto_replays', 'detail')},
                       'items': verify(folder, items)})
    return result


def migration_excluded(control):
    """Index rows a batch wrote whose kind or source item is outside its preview's shareable items."""
    backend, journal = control.backend, MemoryBatches(control.backend.store)
    previews, excluded = {}, []
    for row in journal.index_entries():
        if row['batch_id'] is None:
            continue
        if row['preview_id'] not in previews:
            try:
                previews[row['preview_id']] = {item['id'] for item in load_preview(backend, row['preview_id'])['items']}
            except APIError:
                previews[row['preview_id']] = set()
        if row['kind'] not in KINDS or row['item_id'] not in previews[row['preview_id']]:
            excluded.append({key: row[key] for key in ('path', 'kind', 'item_id', 'batch_id')})
    return excluded
