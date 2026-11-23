"""The normal core.api entrypoint drives the default classifier through a fake CLI."""
import contextlib
import io
import json
import os
import runpy
import signal
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core.api import LocalService
from core.backend import seed
from core.connectors.policy import ManagedSettings

from test_service import request


FAKE = """
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
def option(flag):
    return args[args.index(flag) + 1]

assert set(os.environ) <= {'HOME', 'PATH', '__CF_USER_TEXT_ENCODING', 'LC_CTYPE'}
assert list(Path.cwd().iterdir()) == []
assert '--strict-mcp-config' in args and '--no-session-persistence' in args
prompt = json.loads(sys.stdin.readline())['message']['content']
if option('--model') == 'claude-haiku-4-5':
    assert option('--tools') == '' and '--allowedTools' not in args
    assert 'synthetic inbound text' in prompt
    value = {'category': 'notice', 'urgency': 'normal', 'summary': 'synthetic summary'}
else:
    assert option('--tools') == 'Read,Glob,Grep'
    envelope = json.loads(prompt)
    assert envelope['summary'] == 'synthetic summary'
    assert 'synthetic inbound text' not in prompt
    value = {'draft': 'synthetic draft', 'action': {'target': {'kind': 'core'},
             'action': 'notify', 'arguments': {'text': 'synthetic draft'}}}
sid = option('--session-id')
print(json.dumps({'type': 'assistant', 'session_id': sid,
                  'message': {'content': [{'type': 'text', 'text': json.dumps(value)}]}}), flush=True)
print(json.dumps({'type': 'result', 'session_id': sid, 'is_error': False,
                  'usage': {'input_tokens': 2, 'output_tokens': 3}}), flush=True)
"""
LIMITS = {'bot': {'tokens': 100, 'runs': 3}, 'source': {'wakeups': 3},
          'thread': {'turns': 3, 'hops': 3}, 'global': {'tokens': 100, 'runs': 3, 'wakeups': 3}}


class ProductionTriageTests(unittest.TestCase):
    def test_normal_entry_triages_and_wakes_using_fake_cli(self):
        tmp_root = '/private/tmp' if sys.platform == 'darwin' else None
        with tempfile.TemporaryDirectory(prefix='anpai-triage-entry-', dir=tmp_root) as tmp:
            directory = Path(tmp).resolve()
            executable = directory / 'fake-claude'
            executable.write_text(f'#!{sys.executable} -B\n' + FAKE)
            executable.chmod(0o700)
            data_dir = directory / 'data'
            data_dir.mkdir(mode=0o700)
            (data_dir / 'limits.json').write_text(json.dumps({'timezone': 'UTC', 'limits': LIMITS}))
            (data_dir / 'limits.json').chmod(0o600)
            test = self

            class ProbeService(LocalService):
                """Run the fixture between normal startup and normal shutdown."""
                def start(self):
                    super().start()
                    self.server_thread = self._thread
                    self._thread = SimpleNamespace(join=lambda: test.check_wake(self))
                    return self

                def close(self):
                    self._thread = self.server_thread
                    super().close()

            argv = ['core.api', '--port', '0', '--data-dir', str(data_dir),
                    '--workspace', str(directory), '--claude-command', str(executable)]
            previous_sigterm = signal.getsignal(signal.SIGTERM)
            self.addCleanup(signal.signal, signal.SIGTERM, previous_sigterm)
            child_environment = {key: os.environ[key] for key in ('HOME', 'PATH', 'TMPDIR', 'LC_ALL')
                                 if key in os.environ}
            with (patch('core.api.service.LocalService', ProbeService),
                  patch('core.connectors.claude.claude_executable', return_value=str(executable)),
                  patch('core.connectors.policy.read_managed_settings', return_value=ManagedSettings()),
                  patch.dict(os.environ, child_environment, clear=True),
                  patch.object(sys, 'argv', argv), contextlib.redirect_stdout(io.StringIO())):
                runpy.run_module('core.api', run_name='__main__')

    def check_wake(self, service):
        def call(method, path, body=None, key='fixture'):
            return request(service, method, path, body, headers={'Idempotency-Key': key})[:2]

        definition = {**seed.DEFAULT, 'name': 'Fixture', 'type': 'worker',
            'executors': [{'cli': 'claude-code', 'model': 'fixture-draft', 'effort': 'low'}],
            'listen': {'version': 1, 'rules': [{'match': {'source': 'synthetic'}, 'route': 'wake'}]}}
        self.assertEqual(call('POST', '/v1/bots', definition, 'create-fixture')[0], 201)
        status, ref = call('POST', '/v1/content',
                           {'media_type': 'text/plain', 'text': 'synthetic inbound text'}, 'fixture-content')
        self.assertEqual(status, 201)
        status, event = call('POST', '/v1/events', {'source': 'synthetic', 'sender_id': 'fixture',
            'dedupe_key': 'fixture', 'raw_ref': ref}, 'fixture-event')
        self.assertEqual(status, 201)
        event_id = event['id']
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            event = service.backend.store.get_event(event_id)
            state = event['processing']['status']
            actions = service.backend.store.list_action_invocations(event_id=event_id)['items']
            if actions or state in ('failed', 'limited'):
                break
            time.sleep(.01)
        self.assertEqual((event['route'], event['triage']), ('wake',
            {'category': 'notice', 'urgency': 'normal', 'summary': 'synthetic summary'}))
        self.assertEqual(len(actions), 1, event["processing"])
        self.assertTrue(actions[0]['shadow'])
        self.assertFalse(actions[0]['executed'])


if __name__ == '__main__':
    unittest.main()
