"""In-process event fake: no subprocess, tools, filesystem access or network."""
import json
import uuid

from core.backend import ConnectorError
from core.connectors.service import ClaudeCode


class FakeCode(ClaudeCode):
    # This class is imported only after all three test-mode switches are checked.
    external_isolation_verified = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.external_starts, self.external_inputs, self.external_environments = [], [], []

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
            return super().send(turn, text)
        self.external_inputs.append(json.loads(text))
        self.external_environments.append(turn.environment())
        turn.event('usage', {'input_tokens': 2, 'output_tokens': 3})
        turn.output(json.dumps({'draft': 'synthetic draft', 'action': {
            'target': {'kind': 'core'}, 'action': 'notify', 'arguments': {'text': 'synthetic draft'}}}))
        turn.finish('succeeded')
