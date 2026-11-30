"""Ledger access for the backend: opening, transactions, read bridge and the stream source."""
import os
import secrets
from pathlib import Path

from core.api.events import APIError
from core.store import Store, StoreError

from .redact import decision_history

KINDS = ('bots', 'sessions', 'tasks', 'decisions', 'events')


def ledger(data_dir, *, stream_max_events=None):
    """Open data_dir/ledger.sqlite3. A new database gets a new epoch; restarts keep it."""
    data_dir = Path(data_dir)
    data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    db, marker = data_dir / 'ledger.sqlite3', data_dir / 'ledger.epoch'
    if db.exists() and marker.exists():
        epoch = marker.read_text(encoding='ascii').strip()
    else:
        epoch = secrets.token_hex(16)
        tmp = marker.with_suffix('.tmp')
        tmp.write_text(epoch + '\n', encoding='ascii')
        os.replace(tmp, marker)
    if not db.exists():  # SQLite gives -wal/-shm the mode of the database file
        os.close(os.open(db, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    options = {} if stream_max_events is None else {'stream_max_events': stream_max_events}
    return Store(db, epoch=epoch, **options)


def atomic(store):
    """One ledger transaction; Store calls inside it join it. Store has no public form yet."""
    return store._write()


def rows(store, sql, *args):
    """Read-only bridge until core/store offers list/lookup methods; writes use Store methods."""
    if not sql.lstrip().upper().startswith('SELECT'):
        raise ValueError('read-only bridge')
    with store._lock:
        return [dict(row) for row in store._conn.execute(sql, args)]


class StoreEvents:
    """core.api event source. Objects, epoch and high watermark come from one transaction;
    domain code appends each stream event in the transaction of the change it reports."""

    def __init__(self, store, loaders, redaction_values=tuple):
        self.store, self.loaders = store, loaders
        self.redaction_values = redaction_values

    def snapshot(self):
        with atomic(self.store):
            high = self.store.stream_high_watermark()
            objects = {kind: (self.store.event_snapshot()['events'] if kind == 'events' else
                              list(self.loaders[kind](self.store)) if kind in self.loaders else [])
                       for kind in KINDS}
            secrets = self.redaction_values()
            objects['decisions'] = [decision_history(item, secrets) for item in objects['decisions']]
        return {'epoch': self.store.epoch, 'high_watermark': high, 'objects': objects}

    def page(self, after=0, limit=50, epoch=None):
        if type(after) is not int or after < 0 or type(limit) is not int or not 1 <= limit <= 100:
            raise APIError(400, 'INVALID_REQUEST')
        try:
            result = self.store.stream_events(after=after, limit=limit, epoch=epoch)
        except StoreError as exc:
            if exc.code == 'CURSOR_EXPIRED':
                raise APIError(410, 'CURSOR_EXPIRED') from None
            raise APIError(400, 'INVALID_REQUEST') from None
        secrets = self.redaction_values()
        items = [{'version': 1, **item} for item in result['items']]
        for item in items:
            if item['type'] in ('decision.created', 'decision.answered', 'decision.expired'):
                item['data'] = decision_history(item['data'], secrets)
        return {'items': items,
                'next_after': result['next_after']}
