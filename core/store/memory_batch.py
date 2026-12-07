"""Batch journal for approved shared-memory writes; `MemoryBatches(store)` attaches on demand.

Additive only (lazy `CREATE TABLE IF NOT EXISTS`): the ledger keeps `user_version` 3.

- `stage` writes the batch, its items and each target's pre-existing state in the caller's
  transaction (the human's answer), so a batch exists only for an approved proposal.
- `start` and `finish` bracket the file effects, which run outside the store lock;
  `written` journals one replaced file and upserts its readable index row together.
- A crash leaves `writing`; `recover` turns it into `unknown` and never replays: the schema
  pins `auto_replays` to 0. The disk is compared with the journal by `core.memory.batch.verify`.
- `rollback` releases only index rows that still point at the batch, restoring the row each
  item replaced (`prior_index`), and moves the batch to `rolled_back`.
"""
import hashlib
import json
import re

from .sqlite import StoreError, _json, _now

ROLLBACKABLE = ('done', 'unknown', 'failed')
# Only the shared memory area is the readable index. A lesson or runbook file belongs to
# its knowledge proposal and is never a shared-memory entry.
_INDEXED = '03.knowledge/memory/'
_BATCH = 'id,decision_id,preview_id,principal,state,auto_replays,detail,created_at,updated_at'
_ITEM = 'seq,item_id,path,sha256,kind,source,state,existed,prior_sha256,prior_mode,prior_index,intent_dev,intent_ino'
_INDEX = 'path,id,sha256,batch_id,item_id,preview_id,kind,registered_at'


def entry_id(path):
    """A readable index entry's id is the hash of its shared-area path, so equal bytes at two paths stay two entries."""
    return hashlib.sha256(path.encode('utf-8')).hexdigest()


class MemoryBatches:
    def __init__(self, store):
        self.store, self.db = store, store._conn

    def _exists(self):
        with self.store._lock:
            return self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_batches'").fetchone() is not None

    def _ensure(self):
        with self.store._write():
            self.db.execute("""CREATE TABLE IF NOT EXISTS memory_batches (
                id TEXT PRIMARY KEY,
                decision_id TEXT UNIQUE REFERENCES decisions(id),
                preview_id TEXT NOT NULL,
                principal TEXT NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('approved','writing','done','unknown','failed','rolled_back')),
                auto_replays INTEGER NOT NULL DEFAULT 0 CHECK(auto_replays = 0),
                detail TEXT CHECK(detail IS NULL OR json_valid(detail)),
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            )""")
            self.db.execute("""CREATE TABLE IF NOT EXISTS memory_batch_items (
                batch_id TEXT NOT NULL REFERENCES memory_batches(id),
                seq INTEGER NOT NULL,
                item_id TEXT NOT NULL, path TEXT NOT NULL, sha256 TEXT NOT NULL,
                kind TEXT NOT NULL, source TEXT NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('pending','written')),
                existed INTEGER NOT NULL, prior_sha256 TEXT, prior_mode INTEGER, prior_index TEXT,
                intent_dev INTEGER, intent_ino INTEGER,
                PRIMARY KEY(batch_id, seq)
            )""")
            self.db.execute("""CREATE TABLE IF NOT EXISTS memory_workspace_origins (
                owner_type TEXT NOT NULL CHECK(owner_type IN ('preview','decision','batch','index')),
                owner_id TEXT NOT NULL, path TEXT NOT NULL, dev INTEGER, ino INTEGER,
                PRIMARY KEY(owner_type, owner_id)
            )""")
            self.db.execute("""CREATE TABLE IF NOT EXISTS memory_index (
                path TEXT PRIMARY KEY,
                id TEXT NOT NULL, sha256 TEXT NOT NULL,
                batch_id TEXT REFERENCES memory_batches(id),
                item_id TEXT, preview_id TEXT,
                kind TEXT NOT NULL, registered_at TEXT NOT NULL
            )""")

    @staticmethod
    def _batch(row):
        batch = {key: row[key] for key in _BATCH.split(',')}
        batch['detail'] = json.loads(batch['detail']) if batch['detail'] is not None else None
        return batch

    @staticmethod
    def _item(row):
        item = {key: row[key] for key in _ITEM.split(',')}
        item['existed'] = bool(item['existed'])
        item['prior_index'] = json.loads(item['prior_index']) if item['prior_index'] is not None else None
        return item

    def _upsert(self, path, sha256, kind, batch_id, item_id, preview_id):
        self.db.execute(
            'INSERT INTO memory_index(path,id,sha256,batch_id,item_id,preview_id,kind,registered_at) VALUES(?,?,?,?,?,?,?,?) '
            'ON CONFLICT(path) DO UPDATE SET sha256=excluded.sha256,batch_id=excluded.batch_id,'
            'item_id=excluded.item_id,preview_id=excluded.preview_id,kind=excluded.kind,'
            'registered_at=excluded.registered_at',
            (path, entry_id(path), sha256, batch_id, item_id, preview_id, kind, _now()))

    def bind_origin(self, owner_type, owner_id, origin):
        """Bind once; rebinding an approved operation to another directory conflicts."""
        self._ensure()
        with self.store._write():
            self.db.execute('INSERT OR IGNORE INTO memory_workspace_origins VALUES(?,?,?,?,?)',
                            (owner_type, owner_id, origin['path'], origin['dev'], origin['ino']))
            if self.origin(owner_type, owner_id) != origin:
                raise StoreError('CONFLICT', 'workspace origin changed')

    def origin(self, owner_type, owner_id):
        with self.store._lock:
            exists = self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                     "AND name='memory_workspace_origins'").fetchone()
            if not exists:
                return None
            row = self.db.execute('SELECT path,dev,ino FROM memory_workspace_origins '
                                  'WHERE owner_type=? AND owner_id=?', (owner_type, owner_id)).fetchone()
        return dict(row) if row is not None else None

    def preview_in_origin(self, sha256, origin):
        """The same content-addressed preview can be produced independently in two spaces."""
        with self.store._lock:
            return self.db.execute("""SELECT 1 FROM action_invocations i
                JOIN memory_workspace_origins o ON o.owner_type='preview' AND o.owner_id=i.id
                WHERE i.target_kind='core' AND i.action='memory_preview' AND i.effect='local'
                    AND i.status='succeeded' AND json_extract(i.output_ref,'$.sha256')=?
                    AND o.path=? AND o.dev IS ? AND o.ino IS ? LIMIT 1""",
                (sha256, origin['path'], origin['dev'], origin['ino'])).fetchone() is not None

    def stage(self, batch_id, *, decision_id, preview_id, principal, items, origin=None):
        """Record only the selection tied to an answered Decision and its fresh gate check.

        The caller must also resolve the content-addressed preview and validate each path
        and diff against it. This transaction enforces the durable Decision binding.
        """
        self._ensure()
        now = _now()
        with self.store._write():
            decision = self.store.get_decision(decision_id)
            invocation = self.store.get_action_invocation(decision_id=decision_id)
            action = decision['action'] or {}
            arguments = action.get('arguments') or {}
            checks = invocation['checks']
            if (decision['state'] != 'answered' or decision['answered_by'] != principal
                    or decision['answer'] != decision['action_approve_option']
                    or action.get('target') != {'kind': 'core'} or action.get('action') != 'memory_propose'
                    or invocation['effect'] != 'local' or invocation['arguments'] != arguments
                    or len(checks) < 2 or checks[-1]['decision_id'] != decision_id
                    or checks[-1]['decision_proof'] != 'approval' or checks[-1]['outcome'] != 'allow'):
                raise StoreError('HUMAN_PROOF_REQUIRED', 'approved Decision and fresh gate check required')
            selected = arguments.get('items')
            if (not isinstance(batch_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', batch_id)
                    or arguments.get('preview_id') != preview_id or not isinstance(selected, list) or not selected
                    or any(not isinstance(value, str) for value in selected)
                    or len(set(selected)) != len(selected) or len(items) != len(selected)
                    or [item['item_id'] for item in items] != selected
                    or len({item['path'] for item in items}) != len(items)
                    or any(type(item['seq']) is not int for item in items)
                    or [item['seq'] for item in items] != list(range(1, len(items) + 1))
                    or any(item['sha256'] != item['item_id'] or
                           (item['existed'] and item.get('prior_sha256') != item['sha256']) for item in items)):
                raise StoreError('CONFLICT', 'batch differs from the approved selection')
            if origin is not None and (self.origin('decision', decision_id) != origin
                                       or origin.get('dev') is None or origin.get('ino') is None):
                raise StoreError('CONFLICT', 'batch workspace differs from the reviewed workspace')
            self.db.execute('INSERT INTO memory_batches VALUES(?,?,?,?,?,?,?,?,?)',
                            (batch_id, decision_id, preview_id, principal, 'approved', 0, None, now, now))
            if origin is not None:
                self.bind_origin('batch', batch_id, origin)
            for item in items:
                prior = self.db.execute('SELECT * FROM memory_index WHERE path=?', (item['path'],)).fetchone()
                if prior is not None and not item['existed']:
                    raise StoreError('CONFLICT', 'the target has an existing index entry')
                if prior is not None and item['existed'] and prior['batch_id'] is not None:
                    raise StoreError('CONFLICT', 'the target belongs to another batch')
                if (prior is not None and item['existed'] and origin is not None
                        and self.origin('index', item['path']) != origin):
                    raise StoreError('CONFLICT', 'the existing index belongs to another workspace')
                self.db.execute(
                    'INSERT INTO memory_batch_items VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (batch_id, item['seq'], item['item_id'], item['path'], item['sha256'], item['kind'], item['source'],
                     'pending', int(item['existed']), item.get('prior_sha256'), item.get('prior_mode'),
                     _json({key: prior[key] for key in _INDEX.split(',')}) if prior is not None else None, None, None))

    def has_preview_output(self, sha256):
        """Only the output of a completed local preview can authorize a migration proposal."""
        with self.store._lock:
            return self.db.execute(
                "SELECT 1 FROM action_invocations WHERE target_kind='core' AND action='memory_preview' "
                "AND effect='local' AND status='succeeded' AND json_extract(output_ref,'$.sha256')=? LIMIT 1",
                (sha256,)).fetchone() is not None

    def start(self, batch_id):
        """`approved` → `writing` in one transaction; any other state conflicts."""
        with self.store._write():
            changed = self.db.execute(
                "UPDATE memory_batches SET state='writing',updated_at=? WHERE id=? AND state='approved'",
                (_now(), batch_id)).rowcount
        if changed != 1:
            raise StoreError('CONFLICT', 'batch is not approved')
        return self.get(batch_id)

    def intent(self, batch_id, seq, device, inode):
        """Commit the identity of the temporary file before it is linked into place."""
        with self.store._write():
            changed = self.db.execute(
                "UPDATE memory_batch_items SET intent_dev=?,intent_ino=? WHERE batch_id=? AND seq=? "
                "AND state='pending' AND existed=0 AND intent_ino IS NULL "
                "AND EXISTS(SELECT 1 FROM memory_batches WHERE id=? AND state='writing')",
                (device, inode, batch_id, seq, batch_id)).rowcount
            if changed != 1:
                raise StoreError('CONFLICT', 'batch is not ready for a new file')

    def written(self, batch_id, seq):
        """Journal one replaced file and upsert its readable index row in the same transaction."""
        with self.store._write():
            row = self.db.execute(
                "SELECT i.path,i.sha256,i.kind,i.item_id,i.existed,i.intent_ino,b.preview_id FROM memory_batch_items i "
                "JOIN memory_batches b ON b.id=i.batch_id WHERE i.batch_id=? AND i.seq=? "
                "AND i.state='pending' AND b.state='writing'",
                (batch_id, seq)).fetchone()
            if row is None or (not row['existed'] and row['intent_ino'] is None):
                raise StoreError('CONFLICT', 'item is not pending')
            current = self.db.execute('SELECT 1 FROM memory_index WHERE path=?', (row['path'],)).fetchone()
            if not row['existed'] and current is not None:
                raise StoreError('CONFLICT', 'the target has acquired another index entry')
            self.db.execute("UPDATE memory_batch_items SET state='written' WHERE batch_id=? AND seq=?", (batch_id, seq))
            if not row['existed'] and row['path'].startswith(_INDEXED):
                self._upsert(row['path'], row['sha256'], row['kind'], batch_id, row['item_id'], row['preview_id'])

    def finish(self, batch_id, state, *, detail=None):
        """`writing` → `done` or `failed`; the failure detail commits with the state."""
        if state not in ('done', 'failed'):
            raise StoreError('INVALID_REQUEST', 'a writing batch only finishes done or failed')
        with self.store._write():
            if state == 'done' and self.db.execute(
                    "SELECT 1 FROM memory_batch_items WHERE batch_id=? AND state!='written' LIMIT 1", (batch_id,)
                    ).fetchone() is not None:
                raise StoreError('CONFLICT', 'a batch with pending files cannot succeed')
            changed = self.db.execute(
                'UPDATE memory_batches SET state=?,detail=?,updated_at=? WHERE id=? AND state=?',
                (state, _json(detail) if detail is not None else None, _now(), batch_id, 'writing')).rowcount
        if changed != 1:
            raise StoreError('CONFLICT', 'batch is not writing')
        return self.get(batch_id)

    def recover(self):
        """Startup: a batch a crash left `writing` has an unknown outcome and is never replayed."""
        if not self._exists():
            return 0
        with self.store._write():
            return self.db.execute(
                "UPDATE memory_batches SET state='unknown',updated_at=? WHERE state='writing'", (_now(),)).rowcount

    def get(self, batch_id):
        if not self._exists():
            raise StoreError('NOT_FOUND')
        with self.store._lock:
            row = self.db.execute(f'SELECT {_BATCH} FROM memory_batches WHERE id=?', (batch_id,)).fetchone()
            if row is None:
                raise StoreError('NOT_FOUND')
            items = [self._item(item) for item in self.db.execute(
                f'SELECT {_ITEM} FROM memory_batch_items WHERE batch_id=? ORDER BY seq', (batch_id,)).fetchall()]
        return {**self._batch(row), 'items': items}

    def by_decision(self, decision_id):
        return [self.get(row['id']) for row in self._list('decision_id=?', (decision_id,))]

    def list(self, state=None):
        return [self._batch(row) for row in self._list('state=?', (state,))] if state else [self._batch(row) for row in self._list()]

    def _list(self, where=None, args=()):
        if not self._exists():
            return []
        query = f'SELECT {_BATCH} FROM memory_batches' + (f' WHERE {where}' if where else '') + ' ORDER BY rowid'
        with self.store._lock:
            return self.db.execute(query, args).fetchall()

    def items(self, batch_id):
        if not self._exists():
            raise StoreError('NOT_FOUND')
        with self.store._lock:
            rows = self.db.execute(f'SELECT {_ITEM} FROM memory_batch_items WHERE batch_id=? ORDER BY seq', (batch_id,)).fetchall()
        if not rows:
            raise StoreError('NOT_FOUND')
        return [self._item(row) for row in rows]

    def pending(self):
        """The first `approved` batch, or None when nothing waits for the writer."""
        if not self._exists():
            return None
        with self.store._lock:
            row = self.db.execute("SELECT id FROM memory_batches WHERE state='approved' ORDER BY rowid LIMIT 1").fetchone()
        return dict(row) if row else None

    def index_row(self, path):
        if not self._exists():
            return None
        with self.store._lock:
            row = self.db.execute(f'SELECT {_INDEX} FROM memory_index WHERE path=?', (path,)).fetchone()
        return dict(row) if row else None

    def index_entries(self):
        if not self._exists():
            return []
        with self.store._lock:
            rows = self.db.execute(f'SELECT {_INDEX} FROM memory_index ORDER BY path').fetchall()
        return [dict(row) for row in rows]

    def register(self, path, *, sha256, kind, origin=None):
        """An entry the shared area already held: readable, owned by no batch."""
        self._ensure()
        with self.store._write():
            previous = self.db.execute('SELECT * FROM memory_index WHERE path=?', (path,)).fetchone()
            if previous is not None:
                if (previous['batch_id'] is not None or previous['sha256'] != sha256
                        or (origin is not None and self.origin('index', path) != origin)):
                    raise StoreError('CONFLICT', 'the index entry belongs to another file or workspace')
                return dict(previous)
            if origin is not None:
                self.bind_origin('index', path, origin)
            self._upsert(path, sha256, kind, None, None, None)
        return self.index_row(path)

    def rollback(self, batch_id, report):
        """Release every index row still pointing at the batch (restoring the row it replaced) and keep the report."""
        if not self._exists():
            raise StoreError('NOT_FOUND')
        with self.store._write():
            row = self.db.execute('SELECT state FROM memory_batches WHERE id=?', (batch_id,)).fetchone()
            if row is None:
                raise StoreError('NOT_FOUND')
            if row['state'] == 'rolled_back':
                raise StoreError('CONFLICT', 'batch already rolled back')
            if row['state'] not in ROLLBACKABLE:
                raise StoreError('CONFLICT', 'only a finished, failed or unknown batch rolls back')
            items = self.db.execute(f'SELECT {_ITEM} FROM memory_batch_items WHERE batch_id=? ORDER BY seq',
                                    (batch_id,)).fetchall()
            if (not isinstance(report, list) or len(report) != len(items)
                    or any(not isinstance(result, dict) or result.get('seq') != item['seq']
                           or result.get('path') != item['path']
                           or result.get('action') not in (('absent', 'kept_existing') if item['existed']
                                                          else ('absent', 'removed', 'kept_other_batch'))
                           for result, item in zip(report, items))):
                raise StoreError('CONFLICT', 'rollback requires an item-by-item file inspection')
            for result, item in zip(report, items):
                current = self.db.execute('SELECT batch_id FROM memory_index WHERE path=?', (item['path'],)).fetchone()
                if result['action'] == 'kept_other_batch' and (current is None or current['batch_id'] == batch_id):
                    raise StoreError('CONFLICT', 'index ownership changed during rollback')
                if current is None or current['batch_id'] != batch_id:
                    continue
                if item['prior_index'] is None:
                    self.db.execute('DELETE FROM memory_index WHERE path=?', (item['path'],))
                else:
                    prior = json.loads(item['prior_index'])
                    self.db.execute(f'INSERT OR REPLACE INTO memory_index({_INDEX}) VALUES(?,?,?,?,?,?,?,?)',
                                    tuple(prior[key] for key in _INDEX.split(',')))
            self.db.execute("UPDATE memory_batches SET state='rolled_back',detail=?,updated_at=? WHERE id=?",
                            (_json(report), _now(), batch_id))
        return self.get(batch_id)
