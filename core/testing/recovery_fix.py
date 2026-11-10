"""Offline fault controls; product operations still own every ledger write."""
import asyncio
import json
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
