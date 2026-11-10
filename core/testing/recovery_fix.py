"""Offline fault controls; product operations still own every ledger write."""
import asyncio
import json
import time
from .fake_claude import write_private


def lose_ack(m3, request):
    host, pid = m3.runtime().host, request['id']
    original = host.handlers['event.emit']
    async def emit(plugin_id, params, auth):
        result = await original(plugin_id, params, auth)
        if plugin_id == pid:
            host.handlers['event.emit'] = original
            write_private(m3.root / 'lost-ack.json', json.dumps({'plugin_id': pid, 'committed': True}))
            # The real callback has committed. Break the real pipe before the host
            # can serialize accepted:true; upstream must retain the old cursor.
            host.connections[pid].process.kill()
            raise ConnectionError('synthetic acknowledgement loss')
        return result
    host.handlers['event.emit'] = emit
    return {'armed': True}


def handle(m3, request):
    action, backend = request['action'], m3.tm.backend
    if action == 'stream_probe':
        from core.api import websocket
        if not hasattr(m3, 'stream_timeouts'):
            m3.stream_timeouts = []
            original = websocket.send_frame
            def observe(sock, *args, **kwargs):
                started = time.monotonic()
                try:
                    return original(sock, *args, **kwargs)
                except websocket.SlowConsumer as error:
                    m3.stream_timeouts.append({'port': sock.getpeername()[1],
                        'elapsed': time.monotonic() - started,
                        'remaining': len(error.remaining), 'started': error.started})
                    raise
            # Observe the real timeout only; do not alter socket settings, frames,
            # exception propagation, retention, or the product's close path.
            websocket.send_frame = observe
        return {'timeouts': list(m3.stream_timeouts)}
    if action == 'reconnect':
        pid = request['id']
        host = m3.runtime().host
        backend.m3.config.setdefault('plugin_sources', {})[pid] = list(host.connections[pid].manifest['events'])
        async def start():
            await host.stop(pid)
            await asyncio.sleep(max(0, host.connections[pid].retry_at - host.clock()))
            await host.start(pid)
        m3.submit(start)
        return {'reconnected': True}
    if action == 'backup':
        path = backend.store.daily_backup(m3.root / 'backup')
        return {'path': str(path or next((m3.root / 'backup').glob('*.sqlite')))}
    if action == 'secrets':
        secrets = tuple(request['values'])
        backend.intake.files.secrets = secrets
        backend.action_gate.secrets = secrets
        return {'configured': True}
    raise ValueError('unknown recovery fixture operation')


def durable_snapshot(m3, boundary):
    """Independent read-only WAL reader: never mistakes uncommitted rows for durable data."""
    import subprocess
    import hashlib
    backend = m3.tm.backend
    snapshot = {'boundary': boundary, 'tables': {}, 'content': {}}
    for table in ('events', 'event_links', 'action_invocations', 'event_operations', 'session_turns', 'limits'):
        proc = subprocess.run(['sqlite3', '-readonly', '-json', str(backend.data_dir / 'ledger.sqlite3'),
                               'SELECT * FROM ' + table + ' ORDER BY rowid;'],
                              check=True, capture_output=True, text=True)
        snapshot['tables'][table] = json.loads(proc.stdout or '[]')
    for path in (backend.data_dir / 'content').rglob('*'):
        if path.is_file() and not path.is_symlink():
            snapshot['content'][str(path.relative_to(backend.data_dir))] = hashlib.sha256(path.read_bytes()).hexdigest()
    write_private(m3.root / 'durable-snapshot.json', json.dumps(snapshot))
