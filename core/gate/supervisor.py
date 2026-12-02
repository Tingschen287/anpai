"""Session tool permissions and durable per-turn supervisor read receipts."""
from core.connectors.supervisor import configuration
from core.store import StoreError
from core.store.sqlite import SUPERVISOR_TYPES

_INTERNAL = '@anpai-supervisor-gate'
_READ_PATH = '/supervisor/ledger-read'
_FOREVER = '9999-12-31T23:59:59Z'
_SESSION_TOOLS = frozenset({'get_status', 'get_decisions', 'post_decisions'})
_MEMORY_READ_TOOLS = frozenset({'get_memory', 'get_v1_content_sha256'})
_REVIEW_TOOLS = frozenset({'get_tasks', 'get_tasks_id', 'get_runs_id', 'get_v1_tasks_id_runs',
                           'get_run_scorecard', 'get_v1_tasks_id_reviews', 'post_reviews'})


class SupervisorRoleChanged(StoreError):
    def __init__(self):
        super().__init__('FORBIDDEN', '主管角色已变更或无法确认。请按当前岗位新建会话。')


class SupervisorGate:
    def __init__(self, store, connectors):
        self.store, self.connectors = store, connectors

    def applies(self, session, *, require_matching_role=False):
        bot = self.store.get_bot(session['bot_id'])
        locked_role = self.store._session_bot_definition(session, bot).get('type')
        current_role = bot['definition'].get('type')
        restricted = locked_role is None or locked_role in SUPERVISOR_TYPES or current_role in SUPERVISOR_TYPES
        if restricted and require_matching_role and (locked_role is None or locked_role != current_role):
            raise SupervisorRoleChanged()
        return restricted

    def capability(self, cli):
        config = configuration()
        if config is None:
            return {'effective': False, 'capabilities': [], 'reason': '主管白名单配置无效。'}
        driver = self.connectors.get(cli)
        proven = getattr(driver, 'supervisor_capabilities', None)
        allowed = config['capabilities']
        if isinstance(proven, frozenset) and proven and proven <= allowed.keys():
            return {'effective': True, 'capabilities': sorted(proven)}
        native = config['connectors'].get(cli, {})
        # A connector that verifies its own restriction explains the failed check; the
        # configured reason remains for connectors without such a check.
        detail = getattr(driver, 'supervisor_capability_reason', None)
        reason = detail if isinstance(detail, str) and detail else native.get(
            'reason', '连接器没有已验证的主管限权实现。')
        return {'effective': False, 'capabilities': [], 'reason': reason}

    def require_session(self, bot, executor, *, locked_definition=None):
        current = bot['definition'].get('type') in SUPERVISOR_TYPES
        locked = current if locked_definition is None else locked_definition.get('type') in SUPERVISOR_TYPES
        if current != locked:
            raise StoreError('FORBIDDEN', '主管角色已变更。请按当前岗位新建会话。')
        if current:
            capability = self.capability(executor['cli'])
            if not capability['effective']:
                raise StoreError('FORBIDDEN', capability['reason'])

    def authorize_request(self, session, operation, headers, *, session_callback=False, request_body=None):
        """Authorize the operation and report whether the supervisor allowlist applied."""
        memory_read = (operation in _MEMORY_READ_TOOLS or
                       operation == 'post_actions' and isinstance(request_body, dict)
                       and request_body.get('target') == {'kind': 'core'}
                       and request_body.get('action') == 'read_shared_memory')
        if not self.applies(session, require_matching_role=True):
            if not session_callback or operation in _SESSION_TOOLS or memory_read:
                return False
            if operation in _REVIEW_TOOLS:
                bot = self.store.get_bot(session['bot_id'])
                locked = self.store._session_bot_definition(session, bot)
                if locked and locked.get('type') == bot['definition'].get('type') == 'reviewer':
                    return False
            raise StoreError('FORBIDDEN', '此操作超出会话能力白名单。')
        capability = self.capability(session['cli'])
        if not capability['effective']:
            raise StoreError('FORBIDDEN', capability['reason'])
        if memory_read:
            return True  # The memory handler also checks trust and object visibility.
        configured = configuration()['capabilities']
        for name in capability['capabilities']:
            if operation in configured[name]:
                if name == 'ledger_read_once':
                    if any(key.lower() == 'x-anpai-wait' for key in headers):
                        raise StoreError('FORBIDDEN', '结束本轮，答复或结果会作为新消息送达。')
                    self._read_once(session, operation)
                return True
        raise StoreError('FORBIDDEN', '此操作超出主管能力白名单。')

    def tool_operation(self, name):
        config = configuration()
        operation = config['tools'].get(name) if config and isinstance(name, str) else None
        if operation is None:
            raise StoreError('FORBIDDEN', '此工具超出主管能力白名单。')
        return operation

    def _read_once(self, session, operation):
        sid = session['id']
        with self.store._write():
            turns = self.store._conn.execute(
                "SELECT id FROM session_turns WHERE session_id=? AND state='running' LIMIT 2",
                (sid,)).fetchall()
            if len(turns) != 1:
                raise StoreError('FORBIDDEN', '只有正在执行的主管轮次能查询活账。')
            turn_id = turns[0]['id']
            existing = self.store._conn.execute(
                'SELECT 1 FROM idempotency WHERE principal=? AND method=? AND path=? AND key=?',
                (_INTERNAL, 'INTERNAL', _READ_PATH, turn_id)).fetchone()
            if existing:
                raise StoreError('FORBIDDEN', '每轮只允许一次活账查询。结束本轮，结果会作为新消息送达。')
            receipt = {'session_id': sid, 'turn_id': turn_id, 'operation': operation}
            self.store.execute_idempotent(_INTERNAL, 'INTERNAL', _READ_PATH, turn_id, receipt,
                                          lambda: (200, receipt), expires_at=_FOREVER)
