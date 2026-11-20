"""Capture structured native receipts without changing the legacy connector."""
from .claude import ClaudeConnector


class EvidenceClaudeConnector(ClaudeConnector):
    def _map(self, turn, raw, streamed):
        usage = raw.get('usage') if raw.get('type') == 'result' else None
        turn._a19_usage = usage if isinstance(usage, dict) and usage.get('basis') == 'cumulative' else None
        try:
            super()._map(turn, raw, streamed)
            if raw.get('type') == 'system' and raw.get('subtype') == 'init':
                model = raw.get('model')
                if isinstance(model, str) and model:
                    turn._a19_actual_model = model
        finally:
            turn._a19_usage = None

    def _emit(self, turn, kind, payload):
        usage = getattr(turn, '_a19_usage', None)
        if kind == 'usage' and usage:
            payload = {**payload, 'basis': 'cumulative',
                       'cached_input_tokens': usage.get('cached_input_tokens')}
        return super()._emit(turn, kind, payload)
