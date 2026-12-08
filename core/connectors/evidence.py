"""Capture structured native receipts without changing the legacy connector."""
import logging

from ._supervisor_launch import SUPERVISOR_ALLOWED
from .claude import ClaudeConnector


_LOG = logging.getLogger(__name__)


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
                turn._supervisor_init_seen = True
                self._check_supervisor_tools(turn, raw)
        finally:
            turn._a19_usage = None

    def _check_supervisor_tools(self, turn, raw):
        """Log the tools a supervisor session actually got; never block or change the launch."""
        if not turn.session.restricted:
            return
        tools = raw.get('tools')
        version = raw.get('claude_code_version')
        if not isinstance(tools, list):
            _LOG.info('supervisor tool check unverified: system/init did not report tools (cli %s)', version)
            return
        unexpected = sorted({str(tool) for tool in tools if tool not in SUPERVISOR_ALLOWED})
        if unexpected:
            _LOG.warning('supervisor tool check found tools outside the allowlist: %s (cli %s)',
                         ', '.join(map(str, unexpected)), version)
        else:
            _LOG.debug('supervisor tool check passed: %d tools reported by system/init, all allowed (cli %s)',
                       len(tools), version)

    def _run(self, turn, prompt, refresh_input_lease=None):
        turn._supervisor_init_seen = False
        try:
            return super()._run(turn, prompt, refresh_input_lease)
        finally:
            if turn.session.restricted and not getattr(turn, '_supervisor_init_seen', False):
                _LOG.info('supervisor tool check unverified: no system/init received this turn')

    def _emit(self, turn, kind, payload):
        usage = getattr(turn, '_a19_usage', None)
        if kind == 'usage' and usage:
            payload = {**payload, 'basis': 'cumulative',
                       'cached_input_tokens': usage.get('cached_input_tokens')}
        return super()._emit(turn, kind, payload)
