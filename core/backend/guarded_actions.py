"""Guarded action entry points. All outward work remains a shadow receipt."""
import json
import uuid

from core.api import APIError
from core.gate.guards import _MESSAGE_RULE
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
# 顾问 §21.1：四档的叫法按 classify 实际放进来的东西起。
_STAGE_NAMES = {'shadow': '只出草稿', 'answer': '可以发消息', 'read': '可以查看', 'small': '可以小改动'}
_LEVEL_FIRST = {'shadow': '要出一份草稿', 'answer': '要发一条消息', 'read': '要查看内容', 'small': '要做一处小改动'}
_POLICY_SECOND = {
    ('shadow', False): '发消息、查看、小改动都要先问你',
    ('shadow', True): '发消息、查看要先问你；小改动一律不做',
    ('answer', False): '发消息不用先问你；查看、小改动要先问你',
    ('answer', True): '发消息不用先问你；查看要先问你；小改动一律不做',
    ('read', False): '发消息、查看不用先问你；小改动要先问你',
    ('read', True): '回复、读取不用先问你；小改动一律不做',
    ('small', False): '发消息、查看、小改动都不用先问你',
    ('small', True): '回复、读取不用先问你；小改动一律不做',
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


def _abbrev(text):
    """规则 A3：短写超过 40 个字，留开头 20 个字、结尾 19 个字，中间放「…」。"""
    return text if len(text) <= 40 else text[:20] + '…' + text[-19:]


def _command_short(command):
    """规则 A2：命令短写只取第一个不为空的行。"""
    return _abbrev(next((line for line in command.splitlines() if line.strip()), ''))


def _raw(text):
    """规则 B2、B3：原文照原样；超过 2000 个字留头尾各 1000 个字，中间单独一行。"""
    if len(text) <= 2000:
        return text
    return text[:1000] + f'\n…中间省略 {len(text) - 2000} 个字…\n' + text[-1000:]


def _who(store, who):
    """The initiating employee's name, or nothing when the caller is the window."""
    if not who.get('bot_id'):
        return ''
    try:
        return store.get_bot(who['bot_id'])['name']
    except StoreError:
        return ''


def _context(store, request, who):
    """决定正文（顾问 §21.1）：守卫动作五种样子各有第一行；放行规则写档名和谁要先问你。"""
    arguments = request['arguments']
    if request['action'] == 'set_gate_policy':
        stage, deny = arguments['stage'], bool(arguments.get('deny_small', False))
        return f'要把放行规则改成「{_STAGE_NAMES[stage]}」\n{_POLICY_SECOND[(stage, deny)]}'
    name = _who(store, who)
    rule = arguments.get('rule')
    if rule in ('gitlab_governance', 'windows_host'):
        short = _command_short(arguments['command'])
        lines = [f'{name}要运行：{short}']
        if arguments['command'] != short:  # 规则 B4
            lines.append(_raw(arguments['command']))
        return '\n'.join(lines)
    if rule == _MESSAGE_RULE:
        # 顾问 §21.0 规则 B：要批的原文单独成行、照原样写。命令里嵌了正文也照样保留正文那一行：
        # 命令超过 2000 字时会省略中段，两份只差一个字的正文拼进命令后命令行一样。
        # 第一行用 §21.1 里不带渠道名的写法：这条守卫动作的请求里没有插件编号，core 拿不到渠道显示名。
        return '\n'.join([f'{name}要发一条消息', _raw(arguments['text']), _raw(arguments['command'])])
    if rule == 'reply_language':
        return f'{name}要发一段回复\n' + _raw(arguments['reply'])
    return f'{name}{_LEVEL_FIRST[arguments["level"]]}\n没说具体要做什么'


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
