"""Automatic-work admission using the store's atomic quota and route transaction."""
import json
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from core.store._clock import WindowCheck, parsed

from ._clock import FIELDS, day_window, domain, evidence


_METRICS = {'bot': ('tokens', 'runs'), 'source': ('wakeups',),
            'thread': ('turns', 'hops'), 'global': ('tokens', 'runs', 'wakeups')}
_FOREVER = '9999-12-31T23:59:59Z'


def _utc(value):
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError('timezone-aware datetime required')
    return value.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


class Quota:
    """Limits are trusted startup/test config; all omitted limits are zero.

    Owner 2026-11-11: startup file, manual reset, plugin-supplied thread identity.
    Trips stay latched, including across restart and local-midnight changes.
    """
    def __init__(self, store, limits=None, *, tz='UTC', clock=None, probe=None, elapsed=None):
        self.store, self.zone = store, ZoneInfo(tz)
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.probe, self.elapsed = probe, elapsed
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

    @property
    def _day_ref(self):
        return ('global', '*', 'day', self.zone.key)

    def _check(self, at=None):
        wall = at if at is not None else self.clock()
        _utc(wall)
        return WindowCheck(self.store, wall, self.elapsed)

    def buckets(self, *, bot, source, thread, thread_started_at, amounts, at=None, event_id=None):
        """Return the verified buckets, or None when the window cannot be established."""
        with self.store._write():
            return self._checked_buckets(self._check(at), event_id, dict(
                bot=bot, source=source, thread=thread, thread_started_at=thread_started_at, amounts=amounts))

    def _checked_buckets(self, check, event_id, dimensions):
        started = dimensions['thread_started_at']
        buckets = self._buckets(**(dimensions | {'thread_started_at': started or check.wall}),
                                at=check.wall)
        keys = {domain(bucket) for bucket in buckets}
        starts, unsafe, latest = evidence(check, keys, self.zone, self.store.list_limits())
        thread = next(key for key in keys if key[0] == 'thread')
        origin = event_id or thread[1]
        if event_id is not None:
            verified, _, first = self.store.event_thread_origin(event_id)
            if verified == thread[1]:
                origin = first
        start = started.astimezone(timezone.utc) if started is not None else None
        bad_start = check.invalid(['thread', origin], _utc(start) if start else None,
                                  start is not None and start <= check.wall)
        original = starts[thread]
        if unsafe or len(original) > 1 or (not original and bad_start):
            return None
        if original:
            start = next(iter(original))
        previous = [max(starts[key]) for key in keys - {thread} if starts[key]]
        reference = check.reference(self._day_ref)
        if reference is None:
            return None
        _, gap = reference
        # An owner reset after a boot gap only covers the named scope and key.
        if gap is not None and any(at < gap for at in previous):
            return None
        if check.select(day_window(self.zone), max(previous, default=None), latest, reference) is None:
            return None
        for bucket in buckets:
            if bucket['scope'] == 'thread':
                bucket['window_start'] = _utc(start)
        return buckets

    def _buckets(self, *, bot, source, thread, thread_started_at, amounts, at=None, allow_unknown=False):
        """Resolve all dimensions from authenticated service context and actual usage."""
        if any(not isinstance(x, str) or not x for x in (bot, source, thread)):
            raise ValueError('bot, source and verified thread are required')
        if not isinstance(amounts, dict) or set(amounts) - {'tokens', 'runs', 'wakeups', 'turns', 'hops'}:
            raise ValueError('invalid usage')
        if any((n is not None or not allow_unknown) and (type(n) is not int or n < 0)
               for n in amounts.values()):
            raise ValueError('invalid usage')
        now = at if at is not None else self.clock()
        _utc(now)
        starts = {'day': _utc(day_window(self.zone)(now.astimezone(timezone.utc))),
                  'thread': _utc(thread_started_at)}
        keys = {'bot': bot, 'source': source, 'thread': thread, 'global': '*'}
        result = []
        for scope, metrics in _METRICS.items():
            for metric in metrics:
                period = 'thread' if scope == 'thread' else 'day'
                result.append({'scope': scope, 'key': keys[scope], 'metric': metric,
                    'period': period, 'timezone': self.zone.key, 'window_start': starts[period],
                    'maximum': self.limits[scope, metric],
                    'amount': amounts.get(metric, None if allow_unknown else 0)})
        return result

    def _charges(self, buckets, *, replay=False):
        """When a zero-usage dimension is exhausted, probe it without charging it."""
        rows = self.store.list_limits()
        identity = lambda row: tuple(row[k] for k in FIELDS)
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
            for row in rows:
                if (row['tripped'] and row['key'] == next(b['key'] for b in buckets if b['scope'] == row['scope'])
                        and identity(row) not in {identity(c) for c in charges}):
                    charges.append({k: row[k] for k in ('scope', 'key', 'metric', 'period', 'timezone', 'window_start', 'maximum')} | {'amount': 1})
        if not charges:
            raise ValueError('automatic work must include a positive usage amount')
        return charges

    def status(self):
        with self.store._write():
            rows = self.store.list_limits()
            evidence(self._check(), {('global', '*', 'day', self.zone.key)}, self.zone, rows)
            return {'tripped': self.global_tripped(rows), 'limits': rows}

    def global_tripped(self, rows=None):
        return any(row['scope'] == 'global' and row['tripped']
                   for row in (self.store.list_limits() if rows is None else rows))

    def global_runs_pending(self, snapshot=None, *, except_event=None):
        """Distinguish an in-flight reservation from a spent, tripped bucket."""
        if snapshot is None:
            window = _utc(day_window(self.zone)(self._check().wall.astimezone(timezone.utc)))
            zone, maximum = self.zone.key, self.limits['global', 'runs']
        else:
            bucket = next(row for row in snapshot if row['scope'] == 'global' and row['metric'] == 'runs')
            zone, window, maximum = bucket['timezone'], bucket['window_start'], bucket['maximum']
        used = next((row['used'] for row in self.store.list_limits()
                     if (row['scope'], row['metric'], row['timezone'], row['window_start'])
                     == ('global', 'runs', zone, window)), 0)
        return used < maximum <= used + self.store.reserved_global_runs(zone, window, except_event=except_event)

    def reset_limits(self, scope, key, maximums, principal):
        with self.store._write():
            check = self._check()
            name = (scope, key, 'day', self.zone.key)
            reference = check.reference(self._day_ref)
            keys = {name}
            if reference is not None and reference[0] is None:
                # The reference is shared, so include the global admission history.
                keys.add(self._day_ref)
            starts, unsafe, latest = evidence(check, keys, self.zone, self.store.list_limits())
            previous = max(starts[name], default=None)
            boundary, unverified = None, False
            if previous is not None and name not in unsafe and reference is not None:
                floor, gap = reference
                behind_gap = gap is not None and previous < gap
                day = day_window(self.zone)
                candidate = day(check.wall)
                if not behind_gap:
                    boundary = check.select(day, previous, latest, reference)
                    if boundary is not None and floor is None:
                        check.save_reference(self._day_ref, check.wall, gap)
                if (boundary is None and candidate > previous and (gap is None or candidate >= gap)
                        and (floor is None or (behind_gap and day(floor) == candidate))):
                    # The existing owner reset clears this settled key. Keep a
                    # fence for other keys whose old charges were not reset.
                    boundary, unverified = candidate, True
                    if floor is None:
                        check.save_reference(self._day_ref, check.wall, candidate)
            return self.store.reset_limits(scope, key, maximums, principal, unverified_window=unverified,
                clock_window={self.zone.key: _utc(boundary)} if boundary else None)

    def _boundary(self, name):
        if self.probe is not None:
            self.probe.reached(name)

    def _once(self, event_id, charge_id, kind, request, operation):
        """Keep the original admission response even after clocks or other trips change."""
        if self.probe is not None and self.store._conn.in_transaction:
            raise RuntimeError('fault probes require the outermost transaction')
        fresh = False
        def apply():
            nonlocal fresh
            result = operation()
            fresh = True
            self._boundary('quota_before_commit')
            return 200, result
        _, result = self.store.execute_idempotent('@anpai-quota', 'INTERNAL',
            '/quota/' + kind + '/' + event_id, charge_id, request, apply, expires_at=_FOREVER)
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
        request = {'route': route, 'bot': bot, 'thread': thread,
                   'thread_started_at': _utc(thread_started_at) if thread_started_at is not None else None,
                   'amounts': amounts, 'links': list(links), 'processing': processing,
                   'at': _utc(at) if at is not None else None}
        def apply():
            event = self.store.get_event(event_id)
            dimensions = dict(bot=bot, source=event['source'], thread=thread,
                              thread_started_at=thread_started_at, amounts=amounts)
            if event['route'] is not None:
                prior = self.store._conn.execute(
                    "SELECT response FROM idempotency WHERE principal='@anpai-quota' AND method='INTERNAL' "
                    "AND path=? AND json_extract(response,'$.quota.accepted')=1 ORDER BY rowid LIMIT 1",
                    ('/quota/route/' + event_id,)).fetchone()
                if prior:
                    saved = json.loads(prior['response'])
                    keys = {'bot': bot, 'source': event['source'], 'thread': thread, 'global': '*'}
                    buckets = [{**bucket, 'key': keys[bucket['scope']], 'amount': amounts[bucket['metric']]}
                               for bucket in saved['usage_buckets']]
                    self.store.admit_event_route(event_id, charge_id, self._charges(buckets, replay=True),
                                                 route, links=request['links'], processing=processing)
                    return saved
            check = self._check(at)
            buckets = self._checked_buckets(check, event_id, dimensions)
            if buckets is None:
                check.invalid(['refusal', '/quota/route/' + event_id, charge_id, 'decision'],
                              _utc(check.wall), False)
                state = dict(event.get('processing', {'stage': 'received'}))
                state.update(status='limited', reason='quota window cannot be verified')
                event = self.store.set_event_processing(event_id, state)
                return {'quota': {'accepted': False, 'limits': []}, 'event': event,
                        '_decision_at': _utc(check.wall)}
            result = self.store.admit_event_route(event_id, charge_id, self._charges(buckets), route,
                                                  links=request['links'], processing=processing)
            if result['quota']['accepted']:
                check.charged(self._day_ref)
            result.update(usage_buckets=buckets, _decision_at=_utc(check.wall))
            return result
        # execute_idempotent holds the store transaction across breaker check and routing.
        return self._once(event_id, charge_id, 'route', request, apply)

    def assignment_admission(self, event_id, bot):
        """Charge a listed event without changing its route, inside the turn transaction."""
        event = self.store.get_event(event_id)
        thread, started = self.store.event_thread(event_id)
        check = self._check()
        buckets = self._checked_buckets(check, event_id, {
            'bot': bot, 'source': event['source'], 'thread': thread,
            'thread_started_at': parsed(started),
            'amounts': {'tokens': 0, 'runs': 0, 'wakeups': 1, 'turns': 1, 'hops': 1},
        })
        if buckets is None:
            return None
        charge = 'thread-assignment'
        result = self.store.commit_event_quota(event_id, charge, self._charges(buckets))
        if not result['accepted']:
            return None
        check.charged(self._day_ref)
        # The reset recheck and clock evidence use this receipt for the fresh charge.
        admission = {'quota': result, 'usage_buckets': buckets, '_decision_at': _utc(check.wall)}
        _, saved = self.store.execute_idempotent('@anpai-quota', 'INTERNAL', '/quota/route/' + event_id,
            charge, {'event_id': event_id, 'bot': bot}, lambda: (200, admission), expires_at=_FOREVER)
        return saved

    def commit_usage(self, event_id, charge_id, *, bot, source, thread, thread_started_at,
                     amounts, at=None, automatic=True, snapshot=None):
        """Record actual usage even after overage; unknown dimensions remain null."""
        if not automatic:
            return {'accepted': True, 'limits': []}
        request = {'bot': bot, 'source': source, 'thread': thread,
                   'thread_started_at': _utc(thread_started_at) if thread_started_at is not None else None,
                   'amounts': amounts, 'at': _utc(at) if at is not None else None}
        if snapshot is not None:
            request['snapshot'] = snapshot
        def apply():
            event = self.store.get_event(event_id)
            if event['source'] != source:
                raise ValueError('source mismatch')
            if snapshot is None:
                buckets = self._buckets(bot=bot, source=source, thread=thread,
                    thread_started_at=thread_started_at, amounts=amounts, at=at, allow_unknown=True)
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
        return self._once(event_id, charge_id, 'usage', request, apply)

    def queued_snapshot(self, event, bot, admission):
        """Recheck an already charged wake against current limits before starting it.

        The original charge cannot be silently moved into another quota window.
        Call while holding the store transaction that creates the event turn.
        """
        if not admission.get('quota', {}).get('accepted'):
            return None
        thread, started = self.store.event_thread(event['id'])
        amounts = {'tokens': 0, 'runs': 0, 'wakeups': 1, 'turns': 1, 'hops': 1}
        current = self.buckets(bot=bot, source=event['source'], thread=thread,
                               thread_started_at=parsed(started), amounts=amounts, event_id=event['id'])
        if current is None:
            return None
        original = admission.get('usage_buckets')
        identity = lambda b: tuple(b[k] for k in FIELDS)
        if not isinstance(original, list) or {identity(b) for b in original} != {identity(b) for b in current}:
            return None
        rows = self.store.list_limits()
        if any(b['tripped'] and (b['scope'], b['key']) in {(c['scope'], c['key']) for c in current}
               for b in rows):
            return None
        if self.store.limits_reset_after_admission(event['id'], {(b['scope'], b['key']) for b in current}):
            return None  # old reservations were cleared; never start them for free
        existing = {identity(b): b for b in rows}
        for bucket in current:
            row = existing.get(identity(bucket))
            used = row['used'] if row else 0
            if (row and row['tripped']) or (used > bucket['maximum'] if bucket['amount'] else used >= bucket['maximum']):
                return None
        # The start receipt, event link and Turn are written in one transaction
        # after this check; until known settlement they occupy the slot.
        return None if self.global_runs_pending(current, except_event=event['id']) else current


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
