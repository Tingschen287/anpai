"""Trusted action catalog and shadow-only decisions; no action executor lives here."""
import copy
import threading
import uuid
import weakref

from core.plugin_host.schema import valid
from core.store import StoreError
from . import guards


_STATUS = {'allow': 'shadowed', 'decision': 'awaiting_decision', 'deny': 'denied'}
_LOCK = threading.RLock()
_GATES = weakref.WeakKeyDictionary()
_GUARDED_TOOL = ('core', None, 'guarded_tool')

# The M1 signed-decision fixture already exposes this one core shadow action.
# It has no executor. The default catalog also registers Graph's local rerun.
_NOTIFY = {('core', None, 'notify'): {'effect': 'external', 'outcome': 'allow',
    'parameters': {'type': 'object', 'properties': {'text': {'type': 'string'}},
                   'required': ['text'], 'additionalProperties': False}}}
GRAPH_RERUN = ('plugin', 'graph', 'rerun_node')
GRAPH_RERUN_PARAMETERS = {'type': 'object', 'properties': {
    'project': {'type': 'string'}, 'node': {'type': 'string'},
    'expected_status': {'type': 'string', 'enum': ['rework']},
    'expected_attempt': {'type': 'integer'}},
    'required': ['project', 'node', 'expected_status', 'expected_attempt'], 'additionalProperties': False}


def _key(target, action):
    if not isinstance(target, dict) or not isinstance(action, str) or not action:
        return None
    if target == {'kind': 'core'}:
        return ('core', None, action)
    if (set(target) == {'kind', 'plugin_id'} and target['kind'] == 'plugin'
            and isinstance(target['plugin_id'], str) and target['plugin_id']):
        return ('plugin', target['plugin_id'], action)
    return None


class ActionGate:
    """Catalog and policy come only from trusted startup configuration, never event text."""
    def __init__(self, catalog=None, *, secrets=(), issued_secrets=tuple, probe=None):
        self._lock = threading.RLock()
        self.catalog = copy.deepcopy(_NOTIFY if catalog is None else catalog)
        if catalog is None:
            self.catalog[GRAPH_RERUN] = {'effect': 'local', 'outcome': 'allow',
                                         'parameters': copy.deepcopy(GRAPH_RERUN_PARAMETERS)}
        self._local_permits = {}
        self.local_action_lock = threading.RLock()
        self.secrets = tuple(s for s in secrets if isinstance(s, str) and s)
        self._issued_secrets = issued_secrets
        self.probe = probe
        for key, item in self.catalog.items():
            if (not isinstance(key, tuple) or len(key) != 3
                    or _key({'kind': 'core'} if key[:2] == ('core', None) else
                            {'kind': 'plugin', 'plugin_id': key[1]}, key[2]) != key
                    or not isinstance(item, dict) or set(item) != {'effect', 'outcome', 'parameters'}
                    or item['effect'] not in ('local', 'external')
                    or item['outcome'] not in _STATUS or not isinstance(item['parameters'], dict)):
                raise ValueError('invalid trusted action registration')

    def set_outcome(self, key, outcome):
        """Trusted service configuration only; clients and event content cannot call this."""
        with self._lock:
            if key not in self.catalog or outcome not in _STATUS:
                raise ValueError('invalid trusted action rule')
            self.catalog[key]['outcome'] = outcome

    def evaluate(self, request, *, path=None, declared_effect=None):
        """Return a shadow verdict. Optional path is the authenticated plugin/action pair."""
        denied = {'effect': 'external', 'outcome': 'deny', 'status': 'denied',
                  'shadow': True, 'executed': False}
        if not isinstance(request, dict) or set(request) != {'target', 'action', 'arguments'}:
            return denied
        key = _key(request['target'], request['action'])
        if key == _GUARDED_TOOL:
            return denied
        with self._lock:
            item = self.catalog.get(key)
            if (item is None or not isinstance(request['arguments'], dict)
                    or (path is not None and (not isinstance(path, tuple) or key != ('plugin', *path)))
                    or (declared_effect is not None and declared_effect != item['effect'])
                    or not valid(item['parameters'], request['arguments'])):
                return denied
            outcome, effect = item['outcome'], item['effect']
        local = key == GRAPH_RERUN and effect == 'local' and outcome == 'allow'
        return {'effect': effect, 'outcome': outcome, 'status': 'queued' if local else _STATUS[outcome],
                'shadow': not local, 'executed': False}

    def plugin_gate(self, plugin_id, descriptor, params):
        """Consume an in-process permit for exactly one recorded Graph invocation."""
        with self._lock:
            permitted = self._local_permits.pop(id(params), None) is params
        request = {'target': {'kind': 'plugin', 'plugin_id': plugin_id},
                   'action': params.get('action'), 'arguments': params.get('arguments')}
        verdict = self.evaluate(request, path=(plugin_id, descriptor.get('id')),
                                declared_effect=descriptor.get('effect'))
        return permitted and verdict['effect'] == 'local' and verdict['outcome'] == 'allow'

    def arm_local(self, params):
        with self._lock:
            self._local_permits[id(params)] = params

    def disarm_local(self, params):
        with self._lock:
            self._local_permits.pop(id(params), None)

    def _filter(self, value):
        from core.backend.redact import redact
        return redact(value, secrets=(*self.secrets, *self._issued_secrets()), preserve_keys=True)

    def filter_request(self, request):
        if (self._filter(request['target']) != request['target']
                or self._filter(request['action']) != request['action']):
            raise ValueError('unsafe action identity')
        return {**request, 'arguments': self._filter(request['arguments'])}

    def check_guard(self, store, who, arguments, *, user_message=''):
        """Check the requested rule using the service-authenticated session identity.

        The backend supplies who and, when available, the last trusted human
        instruction. Client claims about labels and the requested language do
        not participate in the verdict.
        """
        rule = guards.rule_name(arguments)
        receipt = {'rule': rule, 'cli': None, 'verdict': 'deny'}
        sid = who['session_id']
        if not sid or who['principal'] != 'session:' + sid:
            return receipt
        session = store.get_session(sid)
        if session['bot_id'] != who['bot_id']:
            return receipt
        receipt['cli'] = session['cli']
        bot = store.get_bot(session['bot_id'])
        if (who['role'] != 'owner' or session['origin'] == 'event'
                or session['state'] in ('ended', 'unknown')
                or bot['definition'].get('trust') != 'owner'
                or store._session_bot_definition(session, bot).get('trust') != 'owner'):
            return receipt
        verdict = guards.apply(rule, arguments, self._filter(bot['name']), user_message)
        if 'rendered_text' in verdict:
            verdict['rendered_text'] = self._filter(verdict['rendered_text'])
        return {**receipt, **verdict}

    def guarded_request(self, arguments):
        """Canonical redacted action used to bind a pending Decision."""
        guards.rule_name(arguments)
        return self.filter_request({'target': {'kind': 'core'}, 'action': 'guarded_tool',
            'arguments': {key: value for key, value in arguments.items()
                          if key not in ('claimed_prefix', 'requested_english')}})

    def record_guarded_action(self, store, who, arguments, save_receipt, *, user_message='',
                              policy_outcome='allow', decision_id=None):
        """Inside the caller's idempotency transaction, save one shadow Action.

        save_receipt(receipt, principal) persists a content Ref. The trusted
        policy may tighten the guard verdict. Shell and outbound execution
        have no path through this method.
        """
        request = self.guarded_request(arguments)
        receipt = self.check_guard(store, who, arguments, user_message=user_message)
        if receipt['cli'] is None or policy_outcome not in _STATUS:
            raise ValueError('invalid guarded action context')
        verdicts = (receipt['verdict'], policy_outcome)
        outcome = 'deny' if 'deny' in verdicts else 'decision' if 'decision' in verdicts else 'allow'
        if outcome == 'decision':
            if not decision_id:
                raise ValueError('pending decision required')
            decision = store.get_decision(decision_id)
            if decision['state'] != 'open' or decision['action'] != request:
                raise ValueError('decision binding mismatch')
        elif decision_id is not None:
            raise ValueError('unexpected decision')
        principal = who['principal']
        ref = save_receipt(receipt, principal)
        return store.create_action_invocation(uuid.uuid4().hex, principal, request['target'], request['action'],
            request['arguments'], effect='external', outcome=outcome, status=_STATUS[outcome],
            shadow=True, decision_id=decision_id, output_ref=ref)

    def record_action(self, store, principal, request, *, decision_id=None, path=None,
                      declared_effect=None):
        """Persist a registered action and its initial check, without executing it."""
        if not isinstance(request, dict) or set(request) != {'target', 'action', 'arguments'}:
            raise ValueError('invalid action')
        request = self.filter_request(request)
        key = _key(request['target'], request['action'])
        item = self.catalog.get(key)
        if (key == _GUARDED_TOOL or item is None or not isinstance(request['arguments'], dict)
                or not valid(item['parameters'], request['arguments'])
                or (path is not None and (not isinstance(path, tuple) or key != ('plugin', *path)))
                or (declared_effect is not None and declared_effect != item['effect'])):
            raise ValueError('invalid action')
        verdict = self.evaluate(request, path=path, declared_effect=declared_effect)
        if verdict['outcome'] == 'decision':
            if not decision_id:
                raise ValueError('pending decision required')
            decision = store.get_decision(decision_id)
            if decision['state'] != 'open' or decision['action'] != request:
                raise ValueError('decision binding mismatch')
        elif decision_id is not None:
            raise ValueError('unexpected decision')
        return store.create_action_invocation(uuid.uuid4().hex, principal, request['target'],
            request['action'], request['arguments'], effect=verdict['effect'],
            outcome=verdict['outcome'], status=verdict['status'], shadow=verdict['shadow'], decision_id=decision_id)

    def save_draft(self, store, event_id, principal, request, text, save_content, *,
                   draft_key='default', decision_id=None, create_decision=None, path=None, declared_effect=None):
        """Filter external text, save its content reference and atomically link the shadow draft.

        save_content(filtered_text, principal) must fsync, register and return the content ref.
        create_decision(filtered_request) may create a needed decision inside the draft transaction.
        """
        if (not isinstance(text, str) or not isinstance(request, dict)
                or set(request) != {'target', 'action', 'arguments'}
                or create_decision is not None and decision_id is not None):
            raise ValueError('invalid draft')
        if self.probe is not None and store._conn.in_transaction:
            raise RuntimeError('fault probes require the outermost transaction')
        request = self.filter_request(request)
        if self.evaluate(request, path=path, declared_effect=declared_effect)['outcome'] == 'deny':
            raise ValueError('draft denied')
        ref = save_content(self._filter(text), principal)
        with store._write(), self._lock:
            verdict = self.evaluate(request, path=path, declared_effect=declared_effect)
            if verdict['outcome'] == 'deny':
                raise ValueError('draft denied')
            if verdict['outcome'] == 'decision':
                if create_decision is not None:
                    decision_id = create_decision(request)
                if not decision_id:
                    raise ValueError('pending decision required')
                decision = store.get_decision(decision_id)
                if decision['state'] != 'open' or decision['action'] != request:
                    raise ValueError('decision binding mismatch')
            elif decision_id is not None:
                raise ValueError('unexpected decision')
            result = store.save_event_draft(event_id, uuid.uuid4().hex, principal, request['target'],
                request['action'], request['arguments'], effect=verdict['effect'],
                outcome=verdict['outcome'], status=verdict['status'], shadow=True,
                output_ref=ref, decision_id=decision_id, draft_key=draft_key)
        if self.probe is not None:
            self.probe.reached('draft_committed')
        return result

    def record_decision(self, store, decision, kind):
        """Called after signed proof consumption, inside the answer transaction."""
        current = store.get_decision(decision['id'])
        if (current != decision or current['state'] != 'answered' or kind not in ('approval', 'denial')
                or (current['answer'] == current['action_approve_option']) != (kind == 'approval')):
            raise StoreError('HUMAN_PROOF_REQUIRED')
        action = current['action']
        if not isinstance(action, dict):
            raise StoreError('CONFLICT')
        try:
            filtered = self._filter(action.get('arguments'))
        except ValueError:
            raise StoreError('FORBIDDEN') from None
        if filtered != action.get('arguments'):
            raise StoreError('FORBIDDEN')
        try:
            invocation = store.get_action_invocation(decision_id=current['id'])
        except StoreError as exc:
            if exc.code != 'NOT_FOUND':
                raise
            # Legacy Decisions can precede an action invocation. The first check is pending.
            invocation = store.create_action_invocation(uuid.uuid4().hex, current['answered_by'],
                action['target'], action['action'], action['arguments'], effect='external',
                outcome='decision', status='awaiting_decision', shadow=True, decision_id=current['id'])
        with self._lock:
            verdict = self.evaluate(action)
            outcome = verdict['outcome'] if kind == 'approval' and verdict['effect'] == invocation['effect'] else 'deny'
            return store.record_gate_check(invocation['id'], outcome, shadow=True,
                decision_id=current['id'], decision_proof=kind, status=_STATUS[outcome])


def bind_gate(store, gate):
    """Bind a service-owned gate before accepting requests; no client can change this binding."""
    if not isinstance(gate, ActionGate):
        raise TypeError('expected ActionGate')
    with _LOCK:
        _GATES[store] = gate


def gate_for(store):
    with _LOCK:
        if store not in _GATES:
            _GATES[store] = ActionGate()
        return _GATES[store]
