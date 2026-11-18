"""Automatic-work admission using the store's atomic quota and route transaction."""
import logging
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from ._clock import MAX_CLOCK_SKEW, warn


_METRICS = {'bot': ('tokens', 'runs'), 'source': ('wakeups',),
            'thread': ('turns', 'hops'), 'global': ('tokens', 'runs', 'wakeups')}
_FOREVER = '9999-12-31T23:59:59Z'
_LOG = logging.getLogger(__name__)


def _utc(value):
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError('timezone-aware datetime required')
    return value.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


class Quota:
    """Limits are trusted startup/test config; all omitted limits are zero.

    Owner 2026-11-11: startup file, manual reset, plugin-supplied thread identity.
    Trips stay latched, including across restart and local-midnight changes.
    """
    def __init__(self, store, limits=None, *, tz='UTC', clock=None, probe=None):
        self.store, self.zone = store, ZoneInfo(tz)
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.probe = probe
        supplied = {} if limits is None else limits
        if not isinstance(supplied, dict) or set(supplied) - _METRICS.keys():
            raise ValueError('invalid limit configuration')
        self.limits = {}
        for scope, metrics in _METRICS.items():
            config = supplied.get(scope, {})
            if not isinstance(config, dict) or set(config) - set(metrics):
                raise ValueError('invalid limit configuration')
            for metric in metrics:
                maximum = config.get(metric, 0)
                if type(maximum) is not int or not 0 <= maximum <= 2**63 - 1:
                    raise ValueError('invalid limit configuration')
                self.limits[scope, metric] = min(maximum, 8) if metric == 'hops' else maximum

    def buckets(self, *, bot, source, thread, thread_started_at, amounts, at=None, allow_unknown=False):
        """Resolve all dimensions from authenticated service context and actual usage."""
        if any(not isinstance(x, str) or not x for x in (bot, source, thread)):
            raise ValueError('bot, source and verified thread are required')
        if not isinstance(amounts, dict) or set(amounts) - {'tokens', 'runs', 'wakeups', 'turns', 'hops'}:
            raise ValueError('invalid usage')
        if any((n is not None or not allow_unknown) and (type(n) is not int or n < 0)
               for n in amounts.values()):
            raise ValueError('invalid usage')
        now = at if at is not None else self.clock()
        now = datetime.fromisoformat(_utc(now).replace('Z', '+00:00'))
        started = datetime.fromisoformat(_utc(thread_started_at).replace('Z', '+00:00'))
        keys = {'bot': bot, 'source': source, 'thread': thread, 'global': '*'}
        # Receipts and windows are durable across restarts and manual resets.
        # Each scope is fenced independently by its own key.
        ceiling = now + MAX_CLOCK_SKEW
        latest, outliers = self.store._quota_recorded_times(keys, after=now, ceiling=ceiling)
        # A conversation's start belongs only to its own lifetime bucket.
        if started > ceiling or started in outliers.get('thread', ()):
            outliers.setdefault('thread', set()).add(started)
        else:
            latest['thread'] = max(latest.get('thread', started), started)
        # A bad future start cannot keep the thread in a future lifetime bucket.
        # Reuse a valid bucket after recovery so subsequent events do not each
        # create a fresh thread allowance.
        thread_window = started if started not in outliers.get('thread', ()) else None
        for row in self.store.list_limits():
            scope = row['scope']
            if scope in keys and row['key'] == keys[scope]:
                recorded = datetime.fromisoformat(row['window_start'].replace('Z', '+00:00')).astimezone(timezone.utc)
                if recorded > ceiling or recorded in outliers.get(scope, ()):
                    outliers.setdefault(scope, set()).add(recorded)
                    continue
                latest[scope] = max(latest.get(scope, recorded), recorded)
                if scope == 'thread':
                    thread_window = max(thread_window, recorded) if thread_window is not None else recorded
        starts = {}
        for scope in _METRICS:
            effective = max(now, latest.get(scope, now))
            if effective > now or scope in outliers:
                warn(_LOG, ('quota', str(self.store.path), scope, keys[scope]),
                     'quota clock rollback detected for %s scope', scope,
                     ignored_future=scope in outliers)
            if scope == 'thread':
                if thread_window is None:
                    thread_window = now
                    while thread_window in outliers.get('thread', ()):
                        thread_window -= timedelta(microseconds=1)
                starts[scope] = _utc(thread_window)
            else:
                day = datetime.combine(effective.astimezone(self.zone).date(), time.min, tzinfo=self.zone)
                starts[scope] = _utc(day)
        result = []
        for scope, metrics in _METRICS.items():
            for metric in metrics:
                period = 'thread' if scope == 'thread' else 'day'
                result.append({'scope': scope, 'key': keys[scope], 'metric': metric,
                    'period': period, 'timezone': self.zone.key, 'window_start': starts[scope],
                    'maximum': self.limits[scope, metric],
                    'amount': amounts.get(metric, None if allow_unknown else 0)})
        return result

    def _charges(self, buckets, *, replay=False, at=None):
        """When a zero-usage dimension is exhausted, probe it without charging it."""
        rows = self.store.list_limits()
        identity = lambda row: tuple(row[k] for k in ('scope', 'key', 'metric', 'period', 'timezone', 'window_start'))
        existing = {identity(row): row for row in rows}
        charges = []
        for item in buckets:
            row = existing.get(identity(item))
            used = row['used'] if row else 0
            exhausted = row['tripped'] if row else False
            if item['amount']:
                charges.append(item)
            elif not replay and (exhausted or used >= item['maximum']):
                charges.append({**item, 'amount': 1})
        # Trips remain latched for each identity until the owner resets them.
        if not replay:
            current = (at if at is not None else self.clock()).astimezone(timezone.utc)
            ceiling = current + MAX_CLOCK_SKEW
            keys = {bucket['scope']: bucket['key'] for bucket in buckets}
            _, outliers = self.store._quota_recorded_times(keys, after=current, ceiling=ceiling)
            for row in rows:
                recorded = datetime.fromisoformat(row['window_start'].replace('Z', '+00:00')).astimezone(timezone.utc)
                valid = recorded <= ceiling and recorded not in outliers.get(row['scope'], ())
                if (row['tripped'] and valid
                        and row['key'] == next(b['key'] for b in buckets if b['scope'] == row['scope'])
                        and identity(row) not in {identity(c) for c in charges}):
                    charges.append({k: row[k] for k in ('scope', 'key', 'metric', 'period', 'timezone', 'window_start', 'maximum')} | {'amount': 1})
        if not charges:
            raise ValueError('automatic work must include a positive usage amount')
        return charges

    def status(self):
        rows = self.store.list_limits()
        now = self.clock().astimezone(timezone.utc)
        ceiling = now + MAX_CLOCK_SKEW
        _, outliers = self.store._quota_recorded_times({'global': '*'}, after=now, ceiling=ceiling)
        return {'tripped': any(row['scope'] == 'global' and row['tripped']
                    and datetime.fromisoformat(row['window_start'].replace('Z', '+00:00')) <= ceiling
                    and datetime.fromisoformat(row['window_start'].replace('Z', '+00:00')) not in outliers.get('global', ())
                    for row in rows), 'limits': rows}

    def _boundary(self, name):
        if self.probe is not None:
            self.probe.reached(name)

    def _once(self, event_id, charge_id, kind, request, operation, *, at=None, not_before=None):
        """Keep the original admission response even after clocks or other trips change."""
        if self.probe is not None and self.store._conn.in_transaction:
            raise RuntimeError('fault probes require the outermost transaction')
        current = at if at is not None else self.clock()
        recorded_at = _utc(current)
        if not_before is not None:
            _utc(not_before)
        fresh = False
        def apply():
            nonlocal fresh
            result = operation(current)
            # Private ledger metadata; never change the response returned to callers.
            result['_quota_decision_at'] = _utc(current)
            fresh = True
            self._boundary('quota_before_commit')
            return 200, result
        _, result = self.store.execute_idempotent('@anpai-quota', 'INTERNAL',
            '/quota/' + kind + '/' + event_id, charge_id, request, apply,
            created_at=recorded_at, expires_at=_FOREVER)
        result.pop('_quota_decision_at', None)
        if fresh:
            self._boundary('quota_committed')
        return result

    def admit_event_route(self, event_id, charge_id, route, *, bot, thread, thread_started_at,
                          amounts, links=(), processing=None, at=None, automatic=True):
        """Atomically charge and route an event. Reuse charge_id, usage and at on retry."""
        if not automatic:
            event = self.store.route_event(event_id, route, links=links, processing=processing)
            return {'quota': {'accepted': True, 'limits': []}, 'event': event}
        if (route != 'wake' or not isinstance(amounts, dict)
                or set(amounts) != {'tokens', 'runs', 'wakeups', 'turns', 'hops'}
                or amounts.get('wakeups') != 1):
            raise ValueError('automatic wake admission requires known usage and one wakeup')
        request = {'route': route, 'bot': bot, 'thread': thread, 'thread_started_at': _utc(thread_started_at),
                   'amounts': amounts, 'links': list(links), 'processing': processing,
                   'at': _utc(at) if at is not None else None}
        def apply(current):
            event = self.store.get_event(event_id)
            buckets = self.buckets(bot=bot, source=event['source'], thread=thread,
                thread_started_at=thread_started_at, amounts=amounts, at=current)
            charges = self._charges(buckets, replay=event['route'] is not None, at=current)
            result = self.store.admit_event_route(event_id, charge_id, charges, route,
                                                  links=request['links'], processing=processing)
            # Persist every bucket, not just the positive admission charges. The
            # outer idempotency transaction commits this with the route.
            result['usage_buckets'] = buckets
            return result
        # execute_idempotent holds the store transaction across breaker check and routing.
        return self._once(event_id, charge_id, 'route', request, apply, at=at, not_before=thread_started_at)

    def commit_usage(self, event_id, charge_id, *, bot, source, thread, thread_started_at,
                     amounts, at=None, automatic=True, snapshot=None):
        """Record actual usage even after overage; unknown dimensions remain null."""
        if not automatic:
            return {'accepted': True, 'limits': []}
        request = {'bot': bot, 'source': source, 'thread': thread, 'thread_started_at': _utc(thread_started_at),
                   'amounts': amounts, 'at': _utc(at) if at is not None else None}
        if snapshot is not None:
            request['snapshot'] = snapshot
        def apply(current):
            event = self.store.get_event(event_id)
            if event['source'] != source:
                raise ValueError('source mismatch')
            if snapshot is None:
                buckets = self.buckets(bot=bot, source=source, thread=thread,
                    thread_started_at=thread_started_at, amounts=amounts, at=current, allow_unknown=True)
            else:
                keys = {'bot': bot, 'source': source, 'thread': thread, 'global': '*'}
                expected = {(scope, metric) for scope, metrics in _METRICS.items() for metric in metrics}
                if (not isinstance(snapshot, list) or len(snapshot) != len(expected)
                        or {(b['scope'], b['metric']) for b in snapshot} != expected
                        or any(b['key'] != keys[b['scope']] for b in snapshot)
                        or not isinstance(amounts, dict) or set(amounts) - {'tokens', 'runs', 'wakeups', 'turns', 'hops'}
                        or any(v is not None and (type(v) is not int or v < 0) for v in amounts.values())):
                    raise ValueError('invalid usage snapshot')
                buckets = [{**b, 'amount': amounts.get(b['metric'])} for b in snapshot]
            return self.store.record_event_usage(event_id, charge_id, buckets)
        return self._once(event_id, charge_id, 'usage', request, apply, at=at, not_before=thread_started_at)

    def queued_snapshot(self, event, bot, admission):
        """Recheck an already charged wake against current limits before starting it.

        The original charge cannot be silently moved into another quota window.
        Call while holding the store transaction that creates the event turn.
        """
        thread, started = self.store.event_thread(event['id'])
        start = datetime.fromisoformat(started.replace('Z', '+00:00'))
        amounts = {'tokens': 0, 'runs': 0, 'wakeups': 1, 'turns': 1, 'hops': 1}
        current = self.buckets(bot=bot, source=event['source'], thread=thread,
                               thread_started_at=start, amounts=amounts)
        original = admission.get('usage_buckets')
        fields = ('scope', 'key', 'metric', 'period', 'timezone', 'window_start')
        identity = lambda b: tuple(b[k] for k in fields)
        if not isinstance(original, list) or {identity(b) for b in original} != {identity(b) for b in current}:
            return None
        rows = self.store.list_limits()
        now = self.clock().astimezone(timezone.utc)
        ceiling = now + MAX_CLOCK_SKEW
        _, outliers = self.store._quota_recorded_times({'global': '*'}, after=now, ceiling=ceiling)
        if any(b['scope'] == 'global' and b['tripped']
               and datetime.fromisoformat(b['window_start'].replace('Z', '+00:00')) <= ceiling
               and datetime.fromisoformat(b['window_start'].replace('Z', '+00:00')) not in outliers.get('global', ())
               for b in rows):
            return None
        if any(self.store.limits_reset_after(b['scope'], b['key'], event['received_at']) for b in current):
            return None  # old reservations were cleared; never start them for free
        existing = {identity(b): b for b in rows}
        for bucket in current:
            row = existing.get(identity(bucket))
            used = row['used'] if row else 0
            if (row and row['tripped']) or (used > bucket['maximum'] if bucket['amount'] else used >= bucket['maximum']):
                return None
        return current


def load_config(path):
    """Read only at startup. Missing means zero; corrupt files stop startup closed."""
    import json
    from zoneinfo import ZoneInfoNotFoundError
    def unique(pairs):
        result = {}
        for key, item in pairs:
            if key in result:
                raise ValueError()
            result[key] = item
        return result
    try:
        value = json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=unique)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, UnicodeError):
        raise ValueError('invalid limits.json: automatic wake disabled; fix file and restart') from None
    try:
        if (not isinstance(value, dict) or set(value) - {'limits', 'timezone'}
                or 'limits' in value and not isinstance(value['limits'], dict)):
            raise ValueError()
        Quota(None, value.get('limits'), tz=value.get('timezone', 'UTC'))
    except (ValueError, TypeError, ZoneInfoNotFoundError):
        raise ValueError('invalid limits.json: automatic wake disabled; fix file and restart') from None
    return value
