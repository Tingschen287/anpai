"""Evidence-based, read-only projection of a Run's execution record."""
import hashlib
import json
import os
import stat
import time
from pathlib import Path

from .events import atomic, rows
from .tasks import authorized, read_identity

MAX_COUNT = 2 ** 63 - 1
DIRECTIONS = {'input': 'input_tokens', 'output': 'output_tokens', 'cached_input': 'cached_input_tokens'}
FAILURES = {'QUOTA', 'QUOTA_EXHAUSTED', 'RATE_LIMIT', 'RATE_LIMITED', 'OVERLOADED', 'NETWORK', 'STUCK'}


def _object(value):
    try:
        result = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return result if isinstance(result, dict) else {}


def _count(value):
    return value if type(value) is int and 0 <= value <= MAX_COUNT else None


def _workspace(backend):
    # Reuse the workspace selected by dispatch; do not infer it from out_dir.
    from .dispatching import _workspace as dispatch_workspace
    return Path(dispatch_workspace(backend))


def _dirfd(backend, workdir):
    """Open each workspace component without following links."""
    if not isinstance(workdir, str) or not workdir or workdir.startswith('/'):
        raise ValueError('invalid workspace path')
    parts = [] if workdir == '.' else workdir.split('/')
    if any(part in ('', '.', '..') for part in parts):
        raise ValueError('invalid workspace path')
    flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(_workspace(backend), flags)
    try:
        for part in parts:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


_IGNORED_DIRS = frozenset({
    '.git', '.hg', '.svn', '.worktrees', 'node_modules', '.venv', 'venv', '__pycache__',
    '.build', 'DerivedData', 'target', 'dist', '.pytest_cache', '.mypy_cache', '.tox',
})
MAX_SCAN_FILES = 2000
MAX_SCAN_BYTES = 16 * 1024 * 1024
MAX_SCAN_SECONDS = 0.25


class _ScanBudgetExceeded(OSError):
    pass


class _ScanBudget:
    def __init__(self):
        self.deadline = time.monotonic() + MAX_SCAN_SECONDS
        self.files = self.bytes = 0

    def check(self):
        if time.monotonic() >= self.deadline:
            raise _ScanBudgetExceeded()


def _digest(fd, name, budget=None):
    filefd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=fd)
    try:
        current = os.fstat(filefd)
        if not stat.S_ISREG(current.st_mode) or current.st_nlink != 1:
            raise OSError('invalid artifact')
        if budget and budget.bytes + current.st_size > MAX_SCAN_BYTES:
            raise _ScanBudgetExceeded()
        digest = hashlib.sha256()
        while True:
            if budget:
                budget.check()
            chunk = os.read(filefd, 1024 * 1024)
            if not chunk:
                break
            if budget:
                budget.check()
                budget.bytes += len(chunk)
                if budget.bytes > MAX_SCAN_BYTES:
                    raise _ScanBudgetExceeded()
            digest.update(chunk)
        after = os.fstat(filefd)
        named = os.stat(name, dir_fd=fd, follow_symlinks=False)
        for info in (after, named):
            if ((info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size) !=
                    (current.st_dev, current.st_ino, current.st_mode, current.st_nlink, current.st_size)
                    or info.st_mtime_ns != current.st_mtime_ns
                    or info.st_ctime_ns != current.st_ctime_ns):
                raise OSError('file changed during hash')
        return digest.hexdigest()
    finally:
        os.close(filefd)


def _files(fd, prefix='', *, budget=None):
    """Stream entries so even a single wide directory obeys the shared deadline."""
    budget = budget or _ScanBudget()
    budget.check()
    found = {}
    with os.scandir(fd) as entries:
        for entry in entries:
            budget.check()
            name = entry.name
            path = prefix + name
            info = entry.stat(follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                if name in _IGNORED_DIRS:
                    continue
                budget.check()
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                try:
                    found.update(_files(child, path + '/', budget=budget))
                finally:
                    os.close(child)
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                budget.files += 1
                if budget.files > MAX_SCAN_FILES:
                    raise _ScanBudgetExceeded()
                found[path] = _digest(fd, name, budget)
    budget.check()
    return found


def snapshot(backend, session):
    """Before a dispatch starts, remember the directory identity and file digests."""
    try:
        fd = _dirfd(backend, session['workdir'])
        try:
            info = os.fstat(fd)
            return {'workdir': session['workdir'], 'identity': (info.st_dev, info.st_ino),
                    'files': _files(fd)}
        finally:
            os.close(fd)
    except (OSError, ValueError, KeyError, RecursionError):
        return None


def capture(backend, initial):
    """Register changed files only if the original directory is still the same."""
    if not initial:
        return None
    try:
        fd = _dirfd(backend, initial['workdir'])
        try:
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino) != initial['identity']:
                return None
            current = _files(fd)
        finally:
            os.close(fd)
    except (OSError, ValueError, RecursionError):
        return None
    prefix = '' if initial['workdir'] == '.' else initial['workdir'] + '/'
    artifacts = [{'path': prefix + path, 'sha256': digest}
                 for path, digest in sorted(current.items()) if initial['files'].get(path) != digest]
    if not artifacts:
        return None
    return {'dir': initial['workdir'], 'identity': list(initial['identity']), 'artifacts': artifacts}


def _artifact_digest(fd, relative, budget):
    parts = relative.split('/')
    if any(part in ('', '.', '..') for part in parts):
        raise ValueError('invalid artifact path')
    parent = os.dup(fd)
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            os.close(parent)
            parent = child
        return _digest(parent, parts[-1], budget)
    finally:
        os.close(parent)


def _artifacts(backend, evidence):
    if not isinstance(evidence, dict) or not isinstance(evidence.get('artifacts'), list):
        return None, []
    workdir = evidence.get('dir')
    artifacts = []
    try:
        fd = _dirfd(backend, workdir)
        try:
            info = os.fstat(fd)
            if [info.st_dev, info.st_ino] != evidence.get('identity'):
                return None, []
            prefix = '' if workdir == '.' else workdir + '/'
            budget = _ScanBudget()
            for ref in evidence['artifacts']:
                if budget.files >= MAX_SCAN_FILES or time.monotonic() >= budget.deadline:
                    break
                if not isinstance(ref, dict):
                    continue
                path, digest = ref.get('path'), ref.get('sha256')
                if not isinstance(path, str) or not path.startswith(prefix) or not isinstance(digest, str):
                    continue
                try:
                    budget.files += 1
                    if _artifact_digest(fd, path[len(prefix):], budget) == digest:
                        artifacts.append({'path': path, 'sha256': digest})
                except (OSError, ValueError):
                    continue
        finally:
            os.close(fd)
    except (OSError, ValueError, TypeError, RecursionError):
        return None, []
    return (workdir if artifacts else None), artifacts


def _sample(event):
    payload = _object(event['payload'])
    sample = payload.get('_a19_usage')
    return sample if isinstance(sample, dict) and sample.get('basis') in ('delta', 'cumulative') else None


def _unknown(reason):
    return {'tokens': None, 'reliability': 'unknown', 'reason_code': reason}


def _usage(store, run):
    events = rows(store, "SELECT seq,payload FROM turn_events WHERE turn_id=? AND kind='usage' AND late=0 ORDER BY seq", run['id'])
    result = {'basis': 'unknown', 'baseline': None,
              **{name: _unknown('MISSING_EVIDENCE') for name in DIRECTIONS}}
    if not events:
        return result
    samples = [_sample(event) for event in events]
    if any(sample is None for sample in samples):
        return result
    basis = samples[0]['basis']
    if any(sample['basis'] != basis for sample in samples):
        return result
    result['basis'] = basis
    dedup, unique = {}, []
    for event, sample in zip(events, samples):
        event_id = sample.get('event_id')
        if not isinstance(event_id, str) or not event_id:
            event_id = 'seq:' + str(event['seq'])
        counts = tuple(sample.get(key) for key in DIRECTIONS.values())
        if event_id in dedup:
            if dedup[event_id] != counts:
                return {**result, **{name: _unknown('CONFLICTING_EVENT') for name in DIRECTIONS}}
            continue
        dedup[event_id] = counts
        unique.append(sample)

    if basis == 'delta' and len(events) > 1 and any(
            not isinstance(sample.get('event_id'), str) or not sample['event_id'] for sample in samples):
        return {**result, **{name: _unknown('MISSING_EVENT_ID') for name in DIRECTIONS}}

    baseline, decreased = None, set()
    if basis == 'cumulative':
        previous = rows(store, 'SELECT id,state FROM session_turns WHERE session_id=? AND rowid < '
                        '(SELECT rowid FROM session_turns WHERE id=?) ORDER BY rowid DESC LIMIT 1',
                        run['session_id'], run['id'])
        if previous and previous[0]['state'] in ('succeeded', 'failed', 'interrupted'):
            checkpoints = rows(store, "SELECT seq,payload FROM turn_events WHERE turn_id=? AND kind='usage' "
                               "AND late=0 AND seq<? ORDER BY seq", previous[0]['id'], events[0]['seq'])
            sample = _sample(checkpoints[-1]) if checkpoints else None
            if sample and sample['basis'] == 'cumulative':
                baseline = {'source_session_id': run['session_id'], 'source_turn_id': previous[0]['id'],
                            'checkpoint_seq': checkpoints[-1]['seq'],
                            **{key: _count(sample.get(key)) for key in DIRECTIONS.values()}}
                result['baseline'] = baseline
                # A counter that has already moved backwards cannot silently
                # become a trustworthy baseline on a later turn.
                history = rows(store, "SELECT e.seq,e.payload FROM turn_events e JOIN session_turns t "
                               "ON t.id=e.turn_id WHERE t.session_id=? AND e.kind='usage' AND e.late=0 "
                               "AND e.seq<=? ORDER BY e.seq", run['session_id'], checkpoints[-1]['seq'])
                last = {}
                for entry in history:
                    historical = _sample(entry)
                    if not historical or historical['basis'] != 'cumulative':
                        continue
                    for key in DIRECTIONS.values():
                        value = _count(historical.get(key))
                        if value is not None:
                            if key in last and value < last[key]:
                                decreased.add(key)
                            last[key] = value
    for name, key in DIRECTIONS.items():
        values = [_count(sample.get(key)) for sample in unique]
        if any(value is None for value in values):
            result[name] = _unknown('INVALID_OR_MISSING')
            continue
        if basis == 'delta':
            value = sum(values)
            if value > MAX_COUNT:
                result[name] = _unknown('OVERFLOW')
                continue
        else:
            base = baseline.get(key) if baseline else None
            if key in decreased:
                result[name] = _unknown('COUNTER_DECREASED')
                continue
            if base is None:
                result[name] = _unknown('MISSING_BASELINE')
                continue
            ordered = [base, *values]
            if any(b < a for a, b in zip(ordered, ordered[1:])):
                result[name] = _unknown('COUNTER_DECREASED')
                continue
            value = values[-1] - base
        result[name] = {'tokens': value, 'reliability': 'verified'}
    return result


def _predecessor(store, run):
    receipts = rows(store, "SELECT path FROM idempotency WHERE principal='@anpai-dispatch' AND method='INTERNAL' "
                    "AND path LIKE '/dispatch/fallback/%' AND key='once' AND status_code=201 "
                    "AND json_extract(response,'$.id')=?", run['id'])
    if len(receipts) != 1:
        return None, None
    previous_id = receipts[0]['path'].removeprefix('/dispatch/fallback/')
    prior = rows(store, 'SELECT id,task_id,task_revision,status FROM runs WHERE task_id=? AND rowid < '
                 '(SELECT rowid FROM runs WHERE id=?) ORDER BY rowid DESC LIMIT 1', run['task_id'], run['id'])
    if (not prior or prior[0]['id'] != previous_id or prior[0]['task_revision'] != run['task_revision']
            or prior[0]['status'] != 'failed'):
        return None, None
    turn = rows(store, 'SELECT state FROM session_turns WHERE id=?', previous_id)
    events = rows(store, "SELECT seq,kind,payload FROM turn_events WHERE turn_id=? AND late=0 ORDER BY seq DESC LIMIT 1", previous_id)
    if not turn or turn[0]['state'] != 'failed' or not events or events[0]['kind'] != 'error':
        return None, None
    payload = _object(events[0]['payload'])
    code = str(payload.get('code') or payload.get('reason') or '').upper()
    if code not in FAILURES:
        return None, None
    return previous_id, {'kind': 'automatic', 'code': code,
                         'evidence_ref': {'turn_id': previous_id, 'event_seq': events[0]['seq']}}


def read(backend, params, query, body, headers):
    with atomic(backend.store):
        who = read_identity(backend, headers)
        store = backend.store
        run = store.get_run(params['id'])
        authorized(store, store.get_task(run['task_id']), who)
        created = rows(store, "SELECT data FROM lifecycle_events WHERE kind='run.created' "
                       "AND json_extract(data,'$.id')=? ORDER BY seq LIMIT 1", run['id'])
        requested = _object(created[0]['data']).get('model') if created else None
        events = rows(store, "SELECT seq,payload FROM turn_events WHERE turn_id=? AND late=0 "
                      "AND kind IN ('done','error') ORDER BY seq DESC", run['id'])
        model = model_ref = artifact_evidence = None
        for event in events:
            payload = _object(event['payload'])
            if model is None and isinstance(payload.get('model'), str) and payload['model']:
                model, model_ref = payload['model'], {'turn_id': run['id'], 'event_seq': event['seq']}
            if artifact_evidence is None:
                artifact_evidence = payload.get('_a19_artifacts')
        previous, reason = _predecessor(store, run)
        result = {'run_id': run['id'], 'requested_model': requested if isinstance(requested, str) else None,
                  'actual_model': model, 'actual_model_ref': model_ref, 'previous_run_id': previous,
                  'change_reason': reason,
                  'usage': _usage(store, run)}
    result['artifact_dir'], result['artifacts'] = _artifacts(backend, artifact_evidence)
    return 200, result


OPERATIONS = {'get_run_scorecard': read}
