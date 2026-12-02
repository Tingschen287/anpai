"""Exercise the weekly review through the schedule receipt on the test socket."""
import hashlib

from core.backend.events import atomic
from core.lines_knowledge import review_proposals, weekly_review
from core.store.schedule_rules import Plan, parse_utc


def install(control):
    store = control.backend.store
    control.observers['proposals'] = lambda root, *, candidate_id=None: proposals(store, candidate_id)
    control.observers['rule_suggestions'] = lambda root, **filters: weekly_review.rule_suggestions(store, **filters)
    control.ticks['weekly_review'] = lambda root, **event: tick(control.backend.m3, **event)


def proposals(store, candidate_id):
    return [review_proposals.get(store, item['id']) for item in store.m5.list_candidates()
            if item['state'] != 'proposed' and candidate_id in (None, item['id'])]


def tick(runtime, *, event_key, utc):
    if not isinstance(event_key, str) or not 0 < len(event_key) <= 128:
        raise ValueError('invalid synthetic schedule key')
    plan_id = 'm5-review-' + hashlib.sha256(event_key.encode()).hexdigest()[:40]
    plan = Plan.parse({'id': plan_id, 'kind': 'weekly', 'schedule': '0 0 * * 5', 'timezone': 'UTC'})
    event = plan.event(parse_utc(utc))
    if not runtime.is_schedule_builtin():
        raise ValueError('built-in schedule plugin is unavailable')
    store = runtime.backend.store
    with atomic(store):
        access = store.get_plugin_access('schedule')
        grants = set(access['grants'])
        if not access['enabled'] or 'events.emit' not in grants:
            store.update_plugin_access('schedule', expected_revision=access['revision'],
                                       enabled=True, grants=sorted(grants | {'events.emit'}))
    event_id = runtime._receive_schedule(event, event)
    result = weekly_review.receipt(store, event_id)
    if result is None:
        raise ValueError('verified schedule event did not reach the weekly review consumer')
    return result
