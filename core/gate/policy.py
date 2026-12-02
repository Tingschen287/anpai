"""Four levels of shadow-only authorization, independent of client claims."""
import shlex

STAGES = ('shadow', 'answer', 'read', 'small')
DEFAULT = {'stage': 'shadow', 'deny_small': False}


def policy(arguments):
    if (not isinstance(arguments, dict) or set(arguments) - {'stage', 'deny_small'}
            or arguments.get('stage') not in STAGES
            or type(arguments.get('deny_small', False)) is not bool):
        raise ValueError('invalid gate policy')
    return {'stage': arguments['stage'], 'deny_small': arguments.get('deny_small', False)}


def transition(previous, proposed):
    return STAGES.index(proposed['stage']) <= STAGES.index(previous['stage']) + 1


def classify(arguments):
    if not isinstance(arguments, dict):
        raise ValueError('invalid action')
    if 'rule' in arguments:
        from .guards import _MESSAGE_RULE, rule_name
        rule = rule_name(arguments)
        if rule == 'reply_language':
            return 'answer'
        if '\n' in arguments['command'] or '\r' in arguments['command']:
            return 'high'
        try:
            lex = shlex.shlex(arguments['command'], posix=True, punctuation_chars=';&|<>`\n')
            lex.whitespace_split, lex.commenters = True, ''
            words = list(lex)
        except ValueError:
            return 'high'
        if not words or any(any(c in word for c in ';&|<>`$()\n') for word in words):
            return 'high'
        if '/' in words[0] or '\\' in words[0]:
            return 'high'
        if rule == _MESSAGE_RULE:
            allowed = (words[:4] in (['dws', 'chat', 'message', 'send'],
                       ['dws', 'chat', 'message', 'send-by-bot'],
                       ['dws', 'chat', 'message', 'send-by-webhook'],
                       ['dws', 'chat', 'message', 'reply'],
                       ['dws', 'im', 'message', 'send'],
                       ['dws', 'ding', 'message', 'send']))
            return 'answer' if allowed else 'high'
        if words[0] in ('echo', 'printf'):
            return 'read'
        if words[:3] in (['glab', 'mr', 'view'], ['gh', 'pr', 'view']):
            return 'read'
        return 'high'
    if (set(arguments) - {'level', 'ask'} or arguments.get('level') not in (*STAGES, 'high')
            or type(arguments.get('ask', False)) is not bool):
        raise ValueError('invalid action level')
    return arguments['level']


def verdict(current, level, *, ask=False):
    if level == 'high' or level == 'small' and current['deny_small']:
        return 'deny'
    if ask or STAGES.index(level) > STAGES.index(current['stage']):
        return 'decision'
    return 'allow'


def tightened(previous, current):
    return (STAGES.index(current['stage']) < STAGES.index(previous['stage'])
            or current['deny_small'] and not previous['deny_small'])


def registered_level(request, levels):
    """Use a service-owned mapping keyed by the complete registered identity."""
    target = request.get('target', {})
    kind = target.get('kind') if isinstance(target, dict) else None
    plugin = target.get('plugin_id') if kind == 'plugin' else None
    return levels.get((kind, plugin, request.get('action')), 'high')
