"""M5 commands on the existing test-only Unix socket."""
import asyncio
import os
from pathlib import Path
import stat
import time
import uuid

from core.backend import views_routes
from core.backend.events import atomic, rows
from core.backend.registry import validate
from core.backend.sessions import issue_identity, live, set_state
from core.store.view_events import ViewEvents

from . import m5_candidates, m5_connector, m5_distribution, m5_memory, m5_memory_read, m5_view_indexes, m5_views
from . import m5_approvals, m5_guard_rules, m5_weekly_review
from . import m5_guard
from . import m5_workspace_health, m5_workspace_requests, m5_load_sources
from .m5_fs import FileOperations


_CLIS = ('claude', 'codex', 'grok', 'kimi', 'opencode', 'antigravity')


class DomainNotImplemented(ValueError):
    def __init__(self, domain):
        super().__init__(f'domain not implemented: {domain}')


def private_root(value, data_dir):
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise ValueError('M5 fixture_root must be an absolute path')
    root = Path(value).resolve(strict=True)
    temp = Path('/tmp').resolve(strict=True)
    data = Path(data_dir).resolve()
    info = root.stat()
    if (root == temp or not root.is_relative_to(temp) or root == data or not data.is_relative_to(root)
            or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise ValueError('M5 fixture_root must be a private temporary parent of data_dir')
    return root


def _destination(root, data_dir, value, name='exports'):
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise ValueError(f'{name} must be an absolute path within fixture_root')
    candidate = Path(value)
    # macOS exposes /tmp as an alias of /private/tmp.
    if candidate.is_relative_to('/tmp'):
        candidate = Path('/tmp').resolve() / candidate.relative_to('/tmp')
    if (candidate == root or not candidate.is_relative_to(root) or '..' in candidate.parts
            or candidate.is_relative_to(data_dir) or data_dir.is_relative_to(candidate)):
        raise ValueError(f'{name} must be inside fixture_root and separate from data_dir')
    for part in (candidate, *candidate.parents):
        if part == root:
            break
        if part.is_symlink() or part.exists() and not part.is_dir():
            raise ValueError(f'{name} must traverse only directories without symlinks')
    return candidate


def _project(value):
    if not isinstance(value, str) or not value.strip() or '\0' in value:
        raise ValueError('project must be a nonempty string')
    return value


class M5Control:
    def __init__(self, backend, fixture_root, state):
        self.backend = backend
        self.fixture_root = fixture_root or str(backend.data_dir.parent)
        self.configurators = {'exports': self._configure_views}
        self.observers = {'facts': self.facts, 'fs': self.observe_fs}
        self.ticks = {}
        self.idle_checks = [lambda: ViewEvents(backend.store).pending() is None]
        self.commands = {
            'configure': self.configure, 'seed': self.seed, 'observe': self.observe,
            'probe': self.probe, 'tick': self.tick, 'session': self.session, 'barrier': self.barrier, 'proof': self.proof,
        }
        self.pending_commands = {
            'task_source': 'knowledge candidates',
        }

        m5_view_indexes.install(self)
        m5_connector.install(self)
        m5_distribution.install(self, _destination)
        m5_candidates.install(self)
        m5_approvals.install(self)
        m5_memory.install(self)
        m5_memory_read.install(self)
        m5_weekly_review.install(self)
        m5_guard.install(self)
        m5_guard_rules.install(self)
        m5_workspace_requests.install(self)
        m5_workspace_health.install(self, _destination)
        m5_load_sources.install(self)
        self.fs = None
        self.journal = state / 'm5-files.jsonl'
        if fixture_root is not None:
            private_root(fixture_root, backend.data_dir)
        # Resume an established cursor before backend startup can replay writes.
        if fixture_root is not None or self.journal.is_file():
            self.start_observing()

    def start_observing(self):
        if self.fs is not None:
            return
        try:
            root = private_root(self.fixture_root, self.backend.data_dir)
        except ValueError:
            return  # Existing test services can run outside M5's fixture boundary.
        # Preserve the cursor on restart, including a previously empty journal.
        with self.journal.open('ab'):
            pass
        self.fs = FileOperations(root, self.backend.data_dir, self.journal)
        self.fs.start()

    def close(self):
        guard_probe = getattr(self, 'guard_probe', None)
        if guard_probe is not None:
            guard_probe.enabled.clear()
        if self.fs is not None:
            self.fs.close()

    def handle(self, request):
        root = private_root(self.fixture_root, self.backend.data_dir)
        command = request.get('cmd')
        if not isinstance(command, str):
            raise ValueError('m5 cmd must be a string')
        handler = self.commands.get(command)
        if handler is None:
            if command in self.pending_commands:
                raise DomainNotImplemented(self.pending_commands[command])
            raise ValueError(f'unknown m5 command: {command}')
        args = {key: value for key, value in request.items() if key not in ('op', 'cmd')}
        return handler(root, **args)

    def _configure_views(self, root, exports):
        destination = _destination(root, self.backend.data_dir, exports)
        return lambda: views_routes.configure(self.backend, destination)

    def configure(self, root, **options):
        unavailable = options.keys() - self.configurators.keys()
        if unavailable:
            raise DomainNotImplemented(', '.join(sorted(unavailable)))
        # Validate the entire request before applying any adapter.
        changes = [self.configurators[key](root, value) for key, value in options.items()]
        for apply in changes:
            apply()
        return {'enabled': True}

    def seed(self, _root, *, project, facts):
        return m5_views.seed(self.backend, project=_project(project), facts=facts)

    def facts(self, _root, *, project):
        return m5_views.observe(self.backend, project=_project(project))

    def observe(self, fixture_root, /, *, channel, **filters):
        if not isinstance(channel, str):
            raise ValueError('observation channel must be a string')
        handler = self.observers.get(channel)
        if handler is None:
            raise DomainNotImplemented(channel)
        return {'records': handler(fixture_root, **filters)}

    def observe_fs(self, fixture_root, /, *, root=None):
        if root is None or self.fs is None:
            raise DomainNotImplemented('fs')
        return self.fs.observe(_destination(fixture_root, self.backend.data_dir, root))

    def probe(self, fixture_root, /, *, root):
        if self.fs is None:
            raise DomainNotImplemented('fs')
        return self.fs.probe(_destination(fixture_root, self.backend.data_dir, root))

    def tick(self, root, *, kind, **event):
        if not isinstance(kind, str):
            raise ValueError('tick kind must be a string')
        handler = self.ticks.get(kind)
        if handler is None:
            raise DomainNotImplemented(kind)
        return handler(root, **event)

    def session(self, _root, *, cli, trust):
        if cli not in _CLIS or trust not in ('owner', 'external'):
            raise ValueError('invalid synthetic CLI or trust')
        backend, store = self.backend, self.backend.store
        origin = 'human' if trust == 'owner' else 'event'
        sid = 'm5-session-' + uuid.uuid4().hex
        name = 'fixture-' + cli
        bot_id = name + '-' + trust
        definition = {
            'name': name, 'avatar': 'fixture', 'type': 'worker', 'mode': 'resident',
            'executors': [{'cli': cli, 'model': 'fixture', 'effort': 'low'}],
            'studio': 'fixture', 'brief': 'fixture/brief.md', 'trust': trust,
            'listen': {'version': 1, 'rules': []},
        }
        validate('BotInput', definition)
        with atomic(store):
            _, bot = store.execute_idempotent(
                '@m5-fixture', 'INTERNAL', '/m5/session-bot', bot_id, definition,
                lambda: (201, store.create_bot(bot_id, name, definition)))
            store.create_session(sid, bot_id, cli, origin, '.')
            store.register_input_resource(sid, cli)
            store.link_session_resource(sid, sid)
            set_state(store, sid, 'idle')
        issue_identity(backend, sid, bot)
        return {'id': backend.identities.token(sid)}

    def proof(self, _root, *, decision_id, answer):
        return self.backend.proof_authority.issue(b'm5-fixture', uuid.uuid4().hex, decision_id, answer)

    def _idle(self):
        backend = self.backend
        runtime, inbox, store = backend.m3, backend.inbox, backend.store

        async def runtime_idle():
            return not (runtime._work or runtime._launching)

        if runtime.loop is not None:
            future = asyncio.run_coroutine_threadsafe(runtime_idle(), runtime.loop)
            try:
                if not future.result(timeout=1):
                    return False
            except TimeoutError:
                future.cancel()
                return False
        with inbox.lock:
            if inbox.launches:
                return False
        gate = backend.action_gate
        if not gate.local_action_lock.acquire(blocking=False):
            return False
        try:
            return not (inbox.ledger.heads() or live(backend)
                        or rows(store, "SELECT 1 FROM m5_event_consumptions WHERE state='processing' LIMIT 1")
                        or not all(check() for check in self.idle_checks))
        finally:
            gate.local_action_lock.release()

    def barrier(self, _root):
        deadline = time.monotonic() + 10
        while not self.backend.closing.is_set() and time.monotonic() < deadline:
            if self._idle():
                return {'idle': True}
            self.backend.closing.wait(.05)
        return {'idle': False}
