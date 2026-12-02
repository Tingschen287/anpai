"""Signed-decision rechecks and durable policy projection from the ledger."""
import json
from pathlib import Path

from core.gate import gate_for
from core.gate.policy import DEFAULT, STAGES, classify, policy, registered_level, tightened, transition, verdict
from core.store import StoreError
from .events import rows


def current_policy(store, *, before=None):
    checks = rows(store, """SELECT a.arguments FROM action_gate_checks g
        JOIN action_invocations a ON a.id=g.invocation_id
        WHERE a.target_kind='core' AND a.action='set_gate_policy'
          AND g.decision_proof='approval' AND g.outcome='allow'
          AND (? IS NULL OR g.rowid<?) ORDER BY g.rowid DESC LIMIT 1""", before, before)
    return policy(json.loads(checks[0]['arguments'])) if checks else DEFAULT.copy()


def trusted_user_message(store, session_id):
    """Use only the latest direct owner message, never an event or bot handoff."""
    if not session_id:
        return ''
    found = rows(store, 'SELECT m."from",m.trust,m.hop,m.mid,m.body_ref FROM session_messages sm '
                 'JOIN messages m ON m.mid=sm.mid WHERE sm.session_id=? ORDER BY sm.seq DESC LIMIT 1', session_id)
    if (not found or found[0]['from'] != 'local' or found[0]['trust'] != 'owner' or found[0]['hop'] != 0
            or rows(store, 'SELECT 1 FROM event_links WHERE message_id=? LIMIT 1', found[0]['mid'])):
        return ''
    try:
        from core.intake.content import ContentFiles
        return ContentFiles(Path(store.path).parent).read(json.loads(found[0]['body_ref']))
    except (OSError, ValueError, KeyError, StoreError):
        return ''


def install_policy(store, gate, backend=None):
    """Apply the same levels to the pre-existing external action catalog."""
    if getattr(gate, '_p15_policy_installed', False):
        return
    original = gate.evaluate
    gate._p15_levels = {('core', None, 'notify'): 'shadow'}
    gate._p15_backend = backend

    def evaluate(request, **kwargs):
        result = original(request, **kwargs)
        if result['effect'] != 'external' or result['outcome'] == 'deny':
            return result
        # notify produces a draft only. Unclassified registered actions are high
        # risk until the service explicitly assigns a trusted level.
        level = registered_level(request, gate._p15_levels)
        level_outcome = verdict(current_policy(store), level)
        outcome = ('deny' if 'deny' in (result['outcome'], level_outcome) else
                   'decision' if 'decision' in (result['outcome'], level_outcome) else 'allow')
        return {**result, 'outcome': outcome,
                'status': {'allow': 'shadowed', 'decision': 'awaiting_decision', 'deny': 'denied'}[outcome]}

    gate.evaluate = evaluate
    gate._p15_base_evaluate = original
    gate._p15_policy_installed = True


def remember_rule(store, gate, invocation, request, *, initial=None, path=None, declared_effect=None):
    """Bind the initial trusted rule to this pending invocation, via the store."""
    base = getattr(gate, '_p15_base_evaluate', None)
    if base is None or invocation['effect'] != 'external' or invocation['outcome'] != 'decision':
        return
    last = base(request, path=path, declared_effect=declared_effect)
    first = initial if initial is not None else last
    order = {'allow': 0, 'decision': 1, 'deny': 2}
    snapshot = {'outcome': min((first['outcome'], last['outcome']), key=order.__getitem__),
                'level': registered_level(request, gate._p15_levels)}
    if request['target']['kind'] == 'plugin':
        snapshot['plugin_access'] = store.get_plugin_access(request['target']['plugin_id'])
    store.execute_idempotent('@anpai-gate', 'INTERNAL', '/gate/rule-snapshot', invocation['id'],
        snapshot, lambda: (201, snapshot), expires_at='9999-12-31T23:59:59Z')


def _rule_still_valid(store, gate, invocation, action, checked):
    snapshots = rows(store, "SELECT response FROM idempotency WHERE principal='@anpai-gate' "
                     "AND method='INTERNAL' AND path='/gate/rule-snapshot' AND key=?", invocation['id'])
    if len(snapshots) != 1:
        return False  # A crash or an old pending action has no provable baseline.
    snapshot = json.loads(snapshots[0]['response'])
    order = {'allow': 0, 'decision': 1, 'deny': 2}
    levels = (*STAGES, 'high')
    if (checked['effect'] != 'external' or order[checked['outcome']] > order[snapshot['outcome']]
            or levels.index(registered_level(action, gate._p15_levels)) > levels.index(snapshot['level'])
            or gate._filter(action['arguments']) != action['arguments']):
        return False
    target = action['target']
    if target['kind'] == 'plugin':
        access = store.get_plugin_access(target['plugin_id'])
        if not access['enabled'] or access != snapshot.get('plugin_access'):
            return False
        backend = getattr(gate, '_p15_backend', None)
        if backend is None:
            return False
        from core.plugin_host import PluginError
        from core.api import APIError
        from .m3_routes import _descriptor
        try:
            path = (target['plugin_id'], action['action'])
            if _descriptor(backend, action, path) != 'external':
                return False
            connection = backend.m3.host.connections[target['plugin_id']]
            backend.m3.host._auth(connection, 'action.invoke')
        except (PluginError, APIError, StoreError, KeyError):
            return False
    return True


def _before_invocation(store, invocation_id):
    checks = rows(store, 'SELECT rowid FROM action_gate_checks WHERE invocation_id=? AND seq=1', invocation_id)
    if len(checks) != 1:
        raise StoreError('CONFLICT')
    return current_policy(store, before=checks[0]['rowid'])


def _valid_session(store, gate, action):
    if gate._filter(action['arguments']) != action['arguments']:
        return False
    principal = action['principal']
    if not principal.startswith('session:'):
        return principal == 'local' and 'rule' not in action['arguments']
    sid = principal[len('session:'):]
    try:
        session = store.get_session(sid)
        bot = store.get_bot(session['bot_id'])
        if (session['origin'] == 'event' or session['state'] in ('ended', 'unknown')
                or bot['definition'].get('trust') != 'owner'
                or store._session_bot_definition(session, bot).get('trust') != 'owner'):
            return False
        if 'rule' in action['arguments']:
            who = {'principal': principal, 'session_id': sid, 'bot_id': session['bot_id'], 'role': 'owner'}
            from core.intake.content import ContentFiles
            original = json.loads(ContentFiles(Path(store.path).parent).read(action['output_ref']))
            current = gate.check_guard(store, who, action['arguments'],
                                       user_message=trusted_user_message(store, sid))['verdict']
            order = {'allow': 0, 'normalize': 0, 'decision': 1, 'deny': 2}
            return current != 'deny' and order[current] <= order[original['verdict']]
        return True
    except (StoreError, ValueError, KeyError, TypeError, OSError):
        return False


def _local_decision(store, gate, decision, kind, invocation):
    """A local action a human just answered: the rule is read again at answer time.

    The catalog must still say local and not deny, and the P15 policy must not have
    tightened since this invocation's first check. An approval that passes is `queued`
    for its domain handler; a refusal, or anything else, ends `denied`."""
    current = store.get_decision(decision['id'])
    action = current.get('action') or {}
    if (current != decision or current['state'] != 'answered' or kind not in ('approval', 'denial')
            or (current['answer'] == current['action_approve_option']) != (kind == 'approval')
            or invocation['status'] != 'awaiting_decision' or invocation['decision_id'] != current['id']
            or invocation['action'] != action.get('action') or invocation['arguments'] != action.get('arguments')):
        raise StoreError('HUMAN_PROOF_REQUIRED')
    if kind == 'denial':
        return store.record_gate_check(invocation['id'], 'deny', shadow=True, decision_id=current['id'],
                                       decision_proof='denial', status='denied')
    prior, present = _before_invocation(store, invocation['id']), current_policy(store)
    try:
        rechecked = gate.evaluate(gate.filter_request(action))
        allowed = (rechecked['effect'] == 'local' and rechecked['outcome'] != 'deny'
                   and not tightened(prior, present))
    except (ValueError, TypeError):
        allowed = False
    return store.record_gate_check(invocation['id'], 'allow' if allowed else 'deny', shadow=not allowed,
        decision_id=current['id'], decision_proof='approval', status='queued' if allowed else 'denied')


def record_decision_gate(store, decision, kind):
    action = decision.get('action') or {}
    special = action.get('target') == {'kind': 'core'} and action.get('action') in ('guarded_tool', 'set_gate_policy')
    gate = gate_for(store)
    if not special:
        # Older decisions may predate an invocation and still use the legacy hook.
        try:
            existing = store.get_action_invocation(decision_id=decision['id'])
        except StoreError as exc:
            if exc.code == 'NOT_FOUND':
                # Only the original built-in draft is safe without an action
                # receipt and original rule snapshot. All others fail closed.
                if (kind != 'denial' and getattr(gate, '_p15_base_evaluate', None) is not None
                        and (action.get('target') != {'kind': 'core'} or action.get('action') != 'notify')):
                    raise StoreError('FORBIDDEN') from None
                return gate.record_decision(store, decision, kind)
            raise
        if existing['effect'] == 'local':
            return _local_decision(store, gate, decision, kind, existing)
        base = getattr(gate, '_p15_base_evaluate', None)
        if (base is None or existing['effect'] != 'external' or kind != 'approval'):
            return gate.record_decision(store, decision, kind)
        current = store.get_decision(decision['id'])
        if (current != decision or current['state'] != 'answered'
                or current['answer'] != current['action_approve_option']
                or existing['status'] != 'awaiting_decision'):
            raise StoreError('HUMAN_PROOF_REQUIRED')
        prior, present = _before_invocation(store, existing['id']), current_policy(store)
        rechecked = base(action)
        try:
            allowed = (_rule_still_valid(store, gate, existing, action, rechecked)
                       and verdict(present, registered_level(action, gate._p15_levels)) != 'deny'
                       and not tightened(prior, present))
        except (ValueError, KeyError, TypeError, StoreError):
            allowed = False
        outcome = 'allow' if allowed else 'deny'
        return store.record_gate_check(existing['id'], outcome, shadow=True,
            decision_id=current['id'], decision_proof='approval',
            status='shadowed' if allowed else 'denied')
    current = store.get_decision(decision['id'])
    if (current != decision or current['state'] != 'answered' or kind not in ('approval', 'denial')
            or (current['answer'] == current['action_approve_option']) != (kind == 'approval')):
        raise StoreError('HUMAN_PROOF_REQUIRED')
    invocation = store.get_action_invocation(decision_id=current['id'])
    if (invocation['status'] != 'awaiting_decision' or invocation['effect'] != 'external'
            or invocation['action'] != action['action'] or invocation['arguments'] != action['arguments']):
        raise StoreError('CONFLICT')
    # A refusal ends the Decision; it does not run or recheck the proposed tool.
    if kind == 'denial' and action['action'] == 'guarded_tool':
        return invocation
    result = 'deny'
    if kind == 'approval':
        try:
            if action['action'] == 'set_gate_policy':
                allowed = invocation['principal'] == 'local' and transition(current_policy(store), policy(action['arguments']))
            else:
                args = action['arguments']
                prior, present = _before_invocation(store, invocation['id']), current_policy(store)
                allowed = (_valid_session(store, gate_for(store), invocation)
                           and not tightened(prior, present)
                           and verdict(present, classify(args)) != 'deny')
            if allowed:
                result = 'allow'
        except (ValueError, KeyError, TypeError):
            pass
    return store.record_gate_check(invocation['id'], result, shadow=True,
        decision_id=current['id'], decision_proof=kind,
        status='shadowed' if result == 'allow' else 'denied')


def notify_decision_events(store, decision_id):
    """Republish complete linked events in the decision's transaction."""
    for link in rows(store, 'SELECT DISTINCT event_id FROM event_links WHERE decision_id=?', decision_id):
        store.append_stream_event('event.received', store.get_event(link['event_id']))
