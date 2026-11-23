"""Independent reviews; the authenticated session supplies the reviewer bot."""
import uuid

from .events import atomic
from .registry import validate
from .tasks import active, history, identity, once, require_owner_trust


def create(backend, params, query, body, headers):
    validate('ReviewInput', body)
    who = identity(backend, headers, write=True, review=True)
    created = []

    def commit():
        active(backend, who)
        review = backend.store.create_review(uuid.uuid4().hex, body, who['bot_id'])
        created.append(True)
        return 201, review

    with atomic(backend.store):
        require_owner_trust(backend.store, who)
        result = once(backend, who, 'POST', '/v1/reviews', headers, body, commit)
    if created and backend.probe is not None:
        backend.probe.reached('review_saved')
    return result


def index(backend, params, query, body, headers):
    return history(backend, params, query, headers, 'reviews', 'reviewer_bot', backend.store.get_review)


OPERATIONS = {'post_reviews': create, 'get_v1_tasks_id_reviews': index}
