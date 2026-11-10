"""Trusted test-only policy registration and actual launch/stdio observations."""
import copy

from core.gate import ActionGate


def handle(fixture, request):
    backend = fixture.tm.backend
    fake = backend.connectors['fake']
    action = request.get('action', 'observe')
    if action == 'install_probe':
        from .effect_probe import Effects
        if not hasattr(fixture, 'effects'):
            fixture.effects = Effects(fixture)
            fixture.effect_selftest = fixture.effects.selftest()
            from .fake_claude import write_private
            write_private(fixture.tm.state / 'effects.enabled', '1')
        # Never clear on reinstallation: startup recovery calls must stay visible.
        return {'selftest': fixture.effect_selftest, 'calls': fixture.effects.snapshot()}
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
    calls = fixture.effects.snapshot() if hasattr(fixture, 'effects') else []
    return {'external_starts': list(fake.external_starts), 'external_inputs': list(fake.external_inputs),
            'external_environments': list(fake.external_environments), 'plugin_requests': [c for c in calls if c['kind'] == 'plugin.request'],
            'calls': calls,
            'isolation_operations': {'tools': 'unavailable', 'workspace_write': 'unavailable',
                                     'shared_memory': 'unavailable'}}
