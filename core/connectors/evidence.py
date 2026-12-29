"""Capture structured native receipts without changing the legacy connector."""
import logging
import re

from ._supervisor_launch import supervisor_allowed
from .claude import ClaudeConnector
from .supervisor import WORKSPACE_READ_ENV


_LOG = logging.getLogger(__name__)
_INVALID = '〈格式不符〉'
_TOOL_NAME = re.compile(r'[A-Za-z0-9_.:-]{1,128}')
_VERSION = re.compile(r'[0-9]+(?:\.[0-9]+){1,3}(?:[-+][0-9A-Za-z.-]{1,32})?')


def _safe(pattern, value):
    """Keep a value that matches `pattern`; otherwise name its type and never echo the value."""
    if isinstance(value, str) and pattern.fullmatch(value):
        return value
    return f'{_INVALID}({type(value).__name__})'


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
        """Log how a supervisor's actual tools differ from the allowlist; never block the launch."""
        if not turn.session.restricted:
            return
        tools = raw.get('tools')
        version = _safe(_VERSION, raw.get('claude_code_version'))
        if not isinstance(tools, list):
            _LOG.warning('supervisor tool check unverified: system/init did not report tools (cli %s)', version)
            return
        reported = {_safe(_TOOL_NAME, tool) for tool in tools}
        allowed = set(supervisor_allowed(turn.session.env.get(WORKSPACE_READ_ENV) == '1'))
        unexpected, missing = sorted(reported - allowed), sorted(allowed - reported)
        if unexpected or missing:
            detail = []
            if unexpected:
                detail.append('unexpected: ' + ', '.join(unexpected))
            if missing:
                detail.append('missing: ' + ', '.join(missing))
            _LOG.warning('supervisor tool check mismatch (%s; cli %s)', '; '.join(detail), version)
        else:
            _LOG.debug('supervisor tool check passed: %d tools reported by system/init, all allowed (cli %s)',
                       len(tools), version)

    def _run(self, turn, prompt, refresh_input_lease=None):
        turn._supervisor_init_seen = False
        try:
            return super()._run(turn, prompt, refresh_input_lease)
        finally:
            if turn.session.restricted and not getattr(turn, '_supervisor_init_seen', False):
                _LOG.warning('supervisor tool check unverified: no system/init received this turn')

    def _emit(self, turn, kind, payload):
        usage = getattr(turn, '_a19_usage', None)
        if kind == 'usage' and usage:
            payload = {**payload, 'basis': 'cumulative',
                       'cached_input_tokens': usage.get('cached_input_tokens')}
        return super()._emit(turn, kind, payload)
