"""Trusted test-only policy registration and actual launch/stdio observations."""
import copy

from core.gate import ActionGate


def handle(fixture, request):
    backend = fixture.tm.backend
    fake, host = backend.connectors['fake'], backend.m3.host
    if not hasattr(fixture, 'action_calls'):
        fixture.action_calls = []
        original = host.request
        async def request_call(plugin_id, method, params=None):
            fixture.action_calls.append({'plugin_id': plugin_id, 'method': method})
            return await original(plugin_id, method, params)
        host.request = request_call
    action = request.get('action', 'observe')
    if action == 'catalog':
        catalog = copy.deepcopy(backend.action_gate.catalog)
        for item in request['items']:
            catalog[tuple(item['key'])] = {k: item[k] for k in ('effect', 'outcome', 'parameters')}
        checked = ActionGate(catalog)
        backend.action_gate.catalog = checked.catalog
    elif action == 'result':
        fake.external_result = copy.deepcopy(request['result'])
    elif action in ('hold', 'release'):
        (fake.external_release.clear if action == 'hold' else fake.external_release.set)()
        if action == 'release':
            pending, fake.external_pending = fake.external_pending, []
            for turn in pending:
                fake.complete_external(turn)
    elif action != 'observe':
        raise ValueError('unknown wake control')
    return {'external_starts': list(fake.external_starts), 'external_inputs': list(fake.external_inputs),
            'external_environments': list(fake.external_environments), 'plugin_requests': list(fixture.action_calls),
            'isolation_operations': {'tools': 'unavailable', 'workspace_write': 'unavailable',
                                     'shared_memory': 'unavailable'}}
