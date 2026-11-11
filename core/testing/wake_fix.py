"""Trusted test-only policy registration and actual launch/stdio observations."""
import copy
import json
from pathlib import Path
import subprocess
import sys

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
    if action == 'install_cli_fixture':
        # Observe the actual production adapter's Popen arguments, then substitute
        # a no-network process; this hook is available only through test mode.
        if hasattr(fixture, 'external_cli_calls'):
            raise ValueError('CLI fixture already installed')
        fixture.external_cli_calls = []
        original = subprocess.Popen
        capture = fixture.tm.state / 'event-cli-input.json'
        program = Path(__file__).with_name('external_cli.py')
        def popen(argv, *args, **kwargs):
            cwd = kwargs.get('cwd')
            external_root = (backend.data_dir / 'external').resolve()
            event_cwd = cwd and Path(cwd).resolve().is_relative_to(external_root)
            # Only the process-identity probe may run unchanged after installation.
            # All other launches are intercepted or rejected, even if CLI flags,
            # executable or cwd regress. The test must never reach a real model.
            if (Path(argv[0]).name == 'ps' and argv[1:2] == ['-p'] and
                    argv[3:] == ['-o', 'pgid=', '-o', 'lstart=', '-o', 'stat=']):
                return original(argv, *args, **kwargs)
            if not event_cwd or Path(argv[0]).name != 'claude' or '--session-id' not in argv:
                raise RuntimeError('unexpected event CLI invocation')
            cwd = Path(cwd)
            fixture.external_cli_calls.append({'argv': list(argv), 'env': dict(kwargs['env']),
                'cwd': str(cwd), 'empty_at_start': not any(cwd.iterdir())})
            native = argv[argv.index('--session-id') + 1]
            return original([sys.executable, '-I', '-B', str(program), native, str(capture)], *args, **kwargs)
        subprocess.Popen = popen
        return {'installed': True}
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
    capture = fixture.tm.state / 'event-cli-input.json'
    return {'external_starts': list(fake.external_starts), 'external_inputs': list(fake.external_inputs),
            'external_environments': list(fake.external_environments), 'plugin_requests': [c for c in calls if c['kind'] == 'plugin.request'],
            'calls': calls,
            'limit_config': [[scope, metric, value] for (scope, metric), value in sorted(backend.quota.limits.items())],
            'external_cli_calls': getattr(fixture, 'external_cli_calls', []),
            'external_cli_input': json.loads(capture.read_text()) if capture.exists() else None,
            'isolation_operations': {'tools': 'unavailable', 'workspace_write': 'unavailable',
                                     'shared_memory': 'unavailable'}}
