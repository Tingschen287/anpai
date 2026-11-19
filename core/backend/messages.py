"""Bot-to-bot forwarding through the unified message channel."""
import secrets

from core.api import APIError
from core.channel import Actor, Channel, ChannelError

from .registry import validate
from .tasks import active, identity, once


STATUS = {'INVALID_REQUEST': 400, 'FORBIDDEN': 403, 'NOT_FOUND': 404, 'CONFLICT': 409,
          'IDEMPOTENCY_CONFLICT': 409, 'RATE_LIMITED': 429}


def forward(backend, params, query, body, headers):
    validate('MessageInput', body)
    who = identity(backend, headers, write=True)
    if who['bot_id'] is None:
        raise APIError(403, 'FORBIDDEN')

    def commit():
        active(backend, who)
        actor = Actor.from_bot(backend.store, who['bot_id'], who['session_id'])
        if actor.trust != 'owner':
            raise APIError(403, 'FORBIDDEN', '这个 bot 已失去转发权限')
        try:
            receipt = Channel(backend.store).forward(
                params['mid'], body, actor=actor, bot_id=body['to'])
        except ChannelError as exc:
            if exc.code == 'RATE_LIMITED':
                # The channel may have saved the wake-limit decision. Commit that
                # audit and the refused response together; raising here rolls both
                # back through the enclosing idempotency transaction.
                return 429, {'error': {'code': exc.code, 'message': exc.code,
                                       'request_id': secrets.token_hex(16)}}
            raise APIError(STATUS.get(exc.code, 409), exc.code, exc.message) from None
        return 201, receipt

    return once(backend, who, 'POST', '/v1/messages/' + params['mid'] + '/forward',
                headers, body, commit)


OPERATIONS = {'post_messages_mid_forward': forward}
