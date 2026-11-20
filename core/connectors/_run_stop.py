"""Read-only inspection of an unknown Run after its connector finishes draining."""
import json
import logging

from core.backend.events import atomic, rows
from core.backend.sessions import PROCESS_AUDIT, now, save_text
from core.store import StoreError

from ._process import ProcessLifecycle
from .claude import _process_key


_LOG = logging.getLogger(__name__)


def _process(info):
    return {'pid': info.pid, 'ppid': info.parent, 'pgid': info.group,
            'session': info.session, 'started': list(info.started)}


def _record(turn, handle):
    # Foreground, inbox and synthetic adapter calls are independent of Run verdicts.
    message = getattr(turn, 'message', None)
    if not isinstance(message, dict) or message.get('kind') != 'dispatch':
        return
    backend, run_id = turn.backend, turn.id
    store = backend.store
    if not rows(store, 'SELECT id FROM runs WHERE id=?', run_id):
        return
    root, proc = handle.root_identity, handle.process
    if proc is None:
        return
    snapshot = handle.observed_descendants | (handle.cancel_snapshot or {})
    if root:
        snapshot[_process_key(root)] = root

    gap = 'PROCESS_IDENTITY_UNAVAILABLE'
    audit = rows(store, 'SELECT response FROM idempotency WHERE principal=? AND method=? AND path=? AND key=?',
                 *PROCESS_AUDIT, run_id)
    if root is not None and audit:
        identity = json.loads(audit[0]['response'])
        if identity['pid'] == root.pid == proc.pid and identity['pgid'] == root.group:
            gap = 'NATIVE_SESSION_UNAVAILABLE'
            if store.get_session(turn.session['id'])['cli_session_id'] and handle.session.native_id:
                gap = 'PROCESS_EXIT_UNCONFIRMED'
                if proc.returncode is not None:
                    try:
                        alive, issue = ProcessLifecycle()._inspect_stop(handle)
                        gap = handle.cleanup_error or issue or ('background_live_process' if alive else None)
                    except (OSError, ValueError, IndexError):
                        gap = 'background_snapshot_unavailable'
    evidence = {'observed_at': now(), 'pid': proc.pid, 'returncode': proc.returncode,
                'process_snapshot': [_process(info) for info in sorted(snapshot.values(), key=_process_key)],
                'gap': gap, 'process_group_stopped': gap is None}
    with atomic(store):
        ref = save_text(backend, json.dumps(evidence, sort_keys=True), 'connector')
        backend.run_resolution.observe(run_id, 'processes', ref)


def record_unknown_stop(turn, handle):
    try:
        _record(turn, handle)
    except (OSError, StoreError, ValueError, KeyError):
        _LOG.warning('Could not persist Run stop inspection')
