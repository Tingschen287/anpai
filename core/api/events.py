"""In-memory event source; replace with a transactional store for production."""
import copy
import secrets
import threading


class APIError(Exception):
    def __init__(self, status, code, message=None):
        super().__init__(message or code)
        self.status = status
        self.code = code
        self.message = message or code


class MemoryEvents:
    """The same lock protects object snapshots, sequence allocation, and retention."""

    def __init__(self, epoch=None, max_events=None):
        self.epoch = epoch or secrets.token_hex(16)
        self.max_events = max_events
        if max_events is not None and max_events < 1:
            raise ValueError('max_events must be positive')
        self._lock = threading.RLock()
        self._events = []
        self._seq = 0
        self._floor = 0
        self._objects = {name: [] for name in ('bots', 'sessions', 'tasks', 'decisions')}

    def publish(self, event_type, data, objects=None):
        """Commit an event and optional complete replacement snapshot together."""
        with self._lock:
            data = copy.deepcopy(data)
            objects = copy.deepcopy(objects)
            self._seq += 1
            event = {'version': 1, 'epoch': self.epoch, 'seq': self._seq,
                     'type': event_type, 'data': data}
            self._events.append(event)
            if objects is not None:
                self._objects = objects
            if self.max_events is not None and len(self._events) > self.max_events:
                self._floor = self._events.pop(0)['seq']
            return copy.deepcopy(event)

    def snapshot(self):
        with self._lock:
            return {'epoch': self.epoch, 'high_watermark': self._seq,
                    'objects': copy.deepcopy(self._objects)}

    def page(self, after=0, limit=50, epoch=None):
        with self._lock:
            if epoch is not None and epoch != self.epoch:
                raise APIError(410, 'CURSOR_EXPIRED')
            if not isinstance(after, int) or isinstance(after, bool) or after < 0:
                raise APIError(400, 'INVALID_REQUEST')
            if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
                raise APIError(400, 'INVALID_REQUEST')
            if after < self._floor:
                raise APIError(410, 'CURSOR_EXPIRED')
            if after > self._seq:
                raise APIError(400, 'INVALID_REQUEST')
            remaining = [event for event in self._events if event['seq'] > after]
            items = remaining[:limit]
            return {'items': copy.deepcopy(items),
                    'next_after': items[-1]['seq'] if len(remaining) > limit else None}
