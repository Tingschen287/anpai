"""Derive quota window evidence from the inner debit ledger."""
import json
from datetime import datetime, time

from core.store._clock import parsed, stamp

FIELDS = ('scope', 'key', 'metric', 'period', 'timezone', 'window_start')
DEBITS = """
SELECT o.rowid, o.event_id, o.kind, o.operation_key, c.value, i.rowid AS receipt,
       i.created_at, json_extract(i.response,'$._decision_at') AS decision_at
FROM event_operations o
JOIN json_each(o.response, CASE o.kind WHEN 'quota' THEN '$.limits' ELSE '$.charges' END) c
LEFT JOIN idempotency i ON i.principal='@anpai-quota' AND i.method='INTERNAL'
 AND i.path='/quota/' || CASE o.kind WHEN 'quota' THEN 'route' ELSE 'usage' END || '/' || o.event_id
 AND i.key=o.operation_key
WHERE json_array(json_extract(c.value,'$.scope'),json_extract(c.value,'$.key'),
                 json_extract(c.value,'$.period'),json_extract(c.value,'$.timezone')) IN (SELECT value FROM json_each(?))
 AND ((o.kind='quota' AND json_extract(o.response,'$.accepted')=1)
   OR (o.kind='usage' AND (json_extract(c.value,'$.amount')>0 OR json_type(c.value,'$.amount')='null')))
"""


def domain(row):
    return row['scope'], row['key'], row['period'], row['timezone']


def day_window(zone):
    return lambda at: datetime.combine(at.astimezone(zone).date(), time.min, zone).astimezone(at.tzinfo)


def evidence(check, keys, zone, rows):
    conn = check.store._conn
    starts = {key: set() for key in keys}
    unsafe, matched = set(), set()
    reset = {}
    latest = None
    day = day_window(zone)
    for order, key, operation, boundary in conn.execute("""
        SELECT rowid, json_array(json_extract(response,'$.scope'),json_extract(response,'$.key')),
               json_extract(response,'$.through_operation'), json_extract(response,'$.clock_window')
        FROM idempotency WHERE principal='@anpai-limits' AND method='INTERNAL' AND path='/limits/reset'
        ORDER BY rowid
    """):
        scope_key = tuple(json.loads(key))
        reset[scope_key] = order, operation
        if boundary:
            key = (*scope_key, 'day', zone.key)
            at = parsed(json.loads(boundary).get(zone.key))
            if key in starts and at is not None:
                identity = ['reset', order, zone.key]
                if check.invalid(identity, stamp(at), day(at) == at):
                    unsafe.add(key)
                else:
                    starts[key].add(at)

    ledger = {tuple(row[f] for f in FIELDS): row for row in rows}
    bindings = json.dumps(list(keys), ensure_ascii=False)
    for path, key, value in conn.execute("""
        SELECT DISTINCT i.path,i.key,coalesce(json_extract(i.response,'$._decision_at'),i.created_at)
        FROM idempotency i,json_each(i.response,'$.usage_buckets') b
        WHERE i.principal='@anpai-quota' AND i.method='INTERNAL' AND i.path LIKE '/quota/route/%'
        AND json_extract(i.response,'$.quota.accepted')=0
        AND json_array(json_extract(b.value,'$.scope'),json_extract(b.value,'$.key'),
                       json_extract(b.value,'$.period'),json_extract(b.value,'$.timezone')) IN (SELECT value FROM json_each(?))
    """, (bindings,)):
        check.invalid(['refusal', path, key, 'decision'], value)
    for row in conn.execute(DEBITS, (bindings,)):
        item = json.loads(row['value'])
        key = domain(item)
        if key not in starts:
            continue
        identity = tuple(item[f] for f in FIELDS)
        receipt = [row['event_id'], row['kind'], row['operation_key'], *identity]
        at = parsed(item['window_start'])
        bad = check.invalid([*receipt, 'window'], item['window_start'],
                            at is not None and (key[2] == 'thread' or day(at) == at))
        decision_at = None
        if row['kind'] == 'quota' and row['receipt'] and key[2] == 'day':
            decision = row['decision_at'] if row['decision_at'] is not None else row['created_at']
            when = parsed(decision)
            if not check.invalid(['admission', row['event_id'], row['operation_key'], key[3], 'decision'],
                                 decision, when is not None and day(when) == at):
                decision_at = when
        order, through = reset.get(key[:2], (0, None))
        covered = (row['rowid'] <= through if through is not None else
                   row['receipt'] is not None and row['receipt'] < order)
        unknown = row['kind'] == 'usage' and item['amount'] is None
        if not covered and not unknown:
            matched.add(identity)
        if unknown or bad or identity not in ledger or not ledger[identity]['used']:
            if not covered:
                unsafe.add(key)
        if not unknown and not bad:
            starts[key].add(at)
            if key[2] == 'day':
                accepted_at = decision_at or at
                latest = max(latest or accepted_at, accepted_at)

    for identity, row in ledger.items():
        key = domain(row)
        if key in starts and row['used'] and identity not in matched:
            unsafe.add(key)
    return starts, unsafe, latest
