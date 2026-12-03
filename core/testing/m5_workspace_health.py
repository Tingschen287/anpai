"""Test-only workspace health ticks through the real schedule receiver."""
import hashlib
import threading
import uuid

from core.backend.events import atomic
from core.store.schedule_rules import Plan, parse_utc
from core.store.workspace_checks import selected_path


def install(control, destination):
    lock = threading.Lock()
    backend = control.backend
    store = backend.store

    def observe(_root, *, path=None, event_key=None):
        if path is not None and not isinstance(path, str):
            raise ValueError('workspace check path must be a string')
        if event_key is not None and not isinstance(event_key, str):
            raise ValueError('workspace check event key must be a string')
        return store.m5.list_workspace_checks(path=path, event_key=event_key)

    def tick(root, *, event_key, utc, path=None):
        if not isinstance(event_key, str) or not 0 < len(event_key) <= 128 or '\0' in event_key:
            raise ValueError('invalid synthetic schedule key')
        plan_id = 'm5-health-' + hashlib.sha256(event_key.encode()).hexdigest()[:40]
        plan = Plan.parse({'id': plan_id, 'kind': 'health', 'schedule': '0 0 * * *', 'timezone': 'UTC'})
        event = plan.event(parse_utc(utc))
        # The test protocol supplies an event key directly; it is the key the
        # real schedule consumer persists and uses to deduplicate its checks.
        event['dedupe_key'] = event_key
        runtime = backend.m3
        if not runtime.is_schedule_builtin():
            raise ValueError('built-in schedule plugin is unavailable')
        with lock:
            current = selected_path(store)
            target = path if path is not None else current
            if target is not None:
                target = destination(root, backend.data_dir, target, 'workspace')
                if not target.is_dir():
                    raise ValueError('workspace must be an existing fixture directory')
                target = str(target)
            existing = runtime.plans.event_by_key(event_key)
            checks = store.m5.list_workspace_checks(event_key=event_key)
            if existing is not None and runtime.intake.files.read(existing['raw_ref']) != event['raw_text']:
                raise ValueError('synthetic schedule key has different event content')
            if path is not None and checks and checks[0]['path'] != target:
                raise ValueError('synthetic schedule key belongs to another workspace')
            if path is not None and not checks and current != target:
                # Selecting via the production action entry keeps the schedule
                # consumer's normal selected-workspace behavior intact.
                body = {'target': {'kind': 'plugin', 'plugin_id': 'workspace'},
                        'action': 'mount', 'arguments': {'path': target}}
                status, result = backend.handle('post_plugins_id_actions_action',
                    {'id': 'workspace', 'action': 'mount'}, {}, body,
                    {'Idempotency-Key': 'm5-health-mount-' + uuid.uuid4().hex})
                if status != 201 or result['status'] != 'succeeded' or selected_path(store) != target:
                    raise ValueError('synthetic workspace could not be selected')
            with atomic(store):
                access = store.get_plugin_access('schedule')
                grants = set(access['grants'])
                if not access['enabled'] or 'events.emit' not in grants:
                    store.update_plugin_access('schedule', expected_revision=access['revision'],
                                               enabled=True, grants=sorted(grants | {'events.emit'}))
            event_id = runtime._receive_schedule(event, event)
            return {'event_id': event_id}

    control.observers['workspace_checks'] = observe

    def projects(_root, *, path=None):
        if path is not None and not isinstance(path, str):
            raise ValueError('workspace path must be a string')
        return store.m5.list_workspace_projects(path=path)

    control.observers['workspace_projects'] = projects
    control.ticks['workspace_health'] = tick
