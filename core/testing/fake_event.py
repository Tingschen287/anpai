"""In-process event fake: no subprocess, tools, filesystem access or network."""
import json
import threading
import uuid

from core.backend import ConnectorError
from core.connectors.service import ClaudeCode


class FakeCode(ClaudeCode):
    # This class is imported only after all three test-mode switches are checked.
    external_isolation = 'verified'
    supervisor_capabilities = frozenset({'conversation', 'decision', 'task', 'dispatch', 'ledger_read_once'})
    supervisor_capability_reason = None  # declared above, nothing is probed

    def _supervisor_launch(self):
        return self.claude.command, None  # the service already approved this test-only connector

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.external_starts, self.external_inputs, self.external_environments = [], [], []
        self.external_release = threading.Event()
        self.external_release.set()
        self.external_pending = []

    def start(self, session, executor):
        if session.get('origin') != 'event':
            return super().start(session, executor)
        policy = session.get('external_policy', {})
        if (policy.get('tools') != [] or policy.get('read_only') is not True
                or policy.get('shared_memory') is not False or policy.get('environment') != {}
                or policy.get('structured_only') is not True or not policy.get('workspace')):
            raise ConnectorError('invalid external policy')
        self.external_starts.append(session)
        return 'fake-event-' + uuid.uuid4().hex

    def send(self, turn, text):
        if turn.session.get('origin') != 'event':
            # Carry the actual turn on the fake process command, not in a session-wide
            # file that another turn could overwrite before the child reads it.
            with self.claude.gate.lock:
                command = self.claude.command
                self.claude.command = (*command, '--anpai-test-turn-id', turn.id)
                try:
                    return super().send(turn, text)
                finally:
                    self.claude.command = command
        self.external_inputs.append(json.loads(text))
        turn.confirm_input()
        self.external_environments.append(turn.environment())
        if not self.external_release.is_set():
            self.external_pending.append(turn)
            return
        self.complete_external(turn)

    def complete_external(self, turn):
        turn.event('usage', {'input_tokens': 2, 'output_tokens': 3})
        turn.output(json.dumps(getattr(self, 'external_result', {'draft': 'synthetic draft', 'action': {
            'target': {'kind': 'core'}, 'action': 'notify', 'arguments': {'text': 'synthetic draft'}}})))
        turn.finish('succeeded')
