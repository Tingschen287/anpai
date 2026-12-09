"""Guarded action entry points. All outward work remains a shadow receipt."""
import json
import uuid

from core.api import APIError
from core.gate.policy import classify, policy, verdict
from core.store import StoreError
from .decisions import create_decision
from .gate import current_policy, install_policy, trusted_user_message
from .m3_routes import _action_view
from .redact import action_history
from .sessions import save_text
from .tasks import active, identity, once, require_owner_trust


_PARAMETERS = {
    'guarded_tool': {'rule': 'string', 'command': 'string', 'text': 'string',
                     'claimed_prefix': 'string', 'reply': 'string', 'requested_english': 'boolean',
                     'level': 'string', 'ask': 'boolean'},
    'set_gate_policy': {'stage': 'string', 'deny_small': 'boolean'},
}


def startup(backend):
    install_policy(backend.store, backend.action_gate, backend)
    for name, fields in _PARAMETERS.items():
        # Descriptions are discoverable but the generic gate and external drafts
        # cannot grant these actions: their dedicated handlers are mandatory.
        schema = {'type': 'object', 'properties': {key: {'type': value} for key, value in fields.items()},
                  'required': ['stage'] if name == 'set_gate_policy' else [], 'additionalProperties': False}
        backend.action_gate.catalog.setdefault(('core', None, name), {
            'effect': 'external', 'outcome': 'deny', 'parameters': schema})


def _view(backend, saved):
    return action_history(_action_view(backend, saved), backend.redaction_values())


def _clip(text, width=60):
    """One line for a decision body: fold whitespace, then cut with 「…」."""
    text = ' '.join(str(text).split())
    return text if len(text) <= width else text[:width] + '…'


def _who(store, who):
    """The initiating employee's name, or nothing when the caller is the window."""
    if not who.get('bot_id'):
        return ''
    try:
        return store.get_bot(who['bot_id'])['name']
    except StoreError:
        return ''


def _context(store, request, who):
    """决定正文：第一行说谁要做什么。运行目录查不到，本批不写第二行。"""
    arguments = request['arguments']
    if request['action'] == 'set_gate_policy':
        return f"{_who(store, who)}要改「{_clip(arguments.get('stage', ''))}」这一步的放行规则"
    command = arguments.get('command')
    return f'{_who(store, who)}要运行：{_clip(command)}' if command else f'{_who(store, who)}要运行一条命令'


def _decision(backend, request, who):
    return create_decision(backend, _context(backend.store, request, who), ['批准', '拒绝'], '拒绝',
                           action=request, action_approve_option='批准', caller=who)['id']


def _save(backend, value, principal):
    ref = save_text(backend, json.dumps(value, ensure_ascii=False, sort_keys=True), principal)
    if principal != 'local':
        backend.store.grant_content(ref['sha256'], 'local')
    return ref


def guarded_tool(backend, params, query, body, headers):
    if params or query:
        raise APIError(400, 'INVALID_REQUEST')
    who = identity(backend, headers, write=True)
    args, gate, store = body['arguments'], backend.action_gate, backend.store
    try:
        level = classify(args)
        request = gate.guarded_request(args) if 'rule' in args else gate.filter_request(body)
        if 'rule' in args and not who['session_id']:
            raise APIError(403, 'FORBIDDEN')
    except (ValueError, KeyError, TypeError):
        raise APIError(400, 'INVALID_REQUEST') from None

    def commit():
        active(backend, who)
        require_owner_trust(store, who)
        if who['session_id'] and store.get_session(who['session_id'])['origin'] == 'event':
            raise APIError(403, 'FORBIDDEN')
        outcome = verdict(current_policy(store), level, ask=args.get('ask', False))
        if 'rule' in args:
            user_message = trusted_user_message(store, who['session_id'])
            receipt = gate.check_guard(store, who, args, user_message=user_message)
            if receipt['verdict'] == 'deny':
                outcome = 'deny'
            elif receipt['verdict'] == 'decision' and outcome == 'allow':
                outcome = 'decision'
            decision_id = _decision(backend, request, who) if outcome == 'decision' else None
            saved = gate.record_guarded_action(store, who, args,
                lambda value, principal: _save(backend, value, principal),
                policy_outcome=outcome, decision_id=decision_id, user_message=user_message)
        else:
            decision_id = _decision(backend, request, who) if outcome == 'decision' else None
            receipt = {'level': level, 'outcome': outcome}
            ref = _save(backend, receipt, who['principal'])
            saved = store.create_action_invocation(uuid.uuid4().hex, who['principal'], request['target'],
                request['action'], request['arguments'], effect='external', outcome=outcome,
                status={'allow': 'shadowed', 'decision': 'awaiting_decision', 'deny': 'denied'}[outcome],
                shadow=True, decision_id=decision_id, output_ref=ref)
        return 201, _view(backend, saved)

    return once(backend, who, 'POST', '/v1/actions', headers, body, commit)


def set_gate_policy(backend, params, query, body, headers):
    if params or query:
        raise APIError(400, 'INVALID_REQUEST')
    who = identity(backend, headers, write=True)
    if who['role'] != 'window' or who['principal'] != 'local':
        raise APIError(403, 'FORBIDDEN')
    try:
        policy(body['arguments'])
        request = backend.action_gate.filter_request(body)
        if request != body:
            raise ValueError('unsafe policy')
    except (ValueError, KeyError, TypeError):
        raise APIError(400, 'INVALID_REQUEST') from None

    def commit():
        decision_id = _decision(backend, request, who)
        ref = _save(backend, {'policy': policy(request['arguments'])}, who['principal'])
        saved = backend.store.create_action_invocation(uuid.uuid4().hex, who['principal'], request['target'],
            request['action'], request['arguments'], effect='external', outcome='decision',
            status='awaiting_decision', shadow=True, decision_id=decision_id, output_ref=ref)
        return 201, _view(backend, saved)

    return once(backend, who, 'POST', '/v1/actions', headers, body, commit)


def record_answer(backend, decision, kind, checked):
    # The policy is projected from the just-committed, signed gate check.
    if checked['decision_id'] != decision['id'] or checked['action'] != 'set_gate_policy':
        raise APIError(409, 'CONFLICT')
