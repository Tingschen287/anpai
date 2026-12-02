"""Private test socket adapter for the real shared-memory session context."""
import threading

from core.backend.briefs import supervisor_input


class Access:
    def __init__(self):
        self.lock = threading.Lock()
        self.targets, self.counts = {}, {}

    def event(self, session_id, stage, memory_id):
        with self.lock:
            if session_id not in self.targets or self.targets[session_id] == memory_id:
                counts = self.counts.setdefault(session_id, {'mounts': 0, 'reads': 0, 'context_hits': 0})
                counts[stage] += 1

    def start(self, session_id, memory_id):
        with self.lock:
            self.targets[session_id] = memory_id
            self.counts[session_id] = {'mounts': 0, 'reads': 0, 'context_hits': 0}

    def observe(self, session_id):
        with self.lock:
            return dict(self.counts.get(session_id, {'mounts': 0, 'reads': 0, 'context_hits': 0}))


def install(control):
    access = Access()
    backend = control.backend
    backend.memory_access_probe = access.event

    def identity(token):
        who = backend.authenticate_session(token)
        if not who:
            raise ValueError('unknown synthetic session')
        return backend.store.get_session(who['session_id'])

    def assemble(_root, *, session_id, memory_id):
        if not isinstance(memory_id, str) or not memory_id:
            raise ValueError('memory_id must be a nonempty string')
        session = identity(session_id)
        access.start(session['id'], memory_id)
        return {'context': supervisor_input(backend, session, 'Synthetic request', memory_id=memory_id)}

    control.commands['read_shared_memory'] = assemble
    control.observers['memory_access'] = lambda _root, *, session_id: access.observe(identity(session_id)['id'])
