# M3 store interfaces

`Store` is the only SQLite writer. Its methods below accept trusted, already
validated service inputs; authentication, source permissions, secret filtering,
content-file fsync/rename, and grant checks remain the caller's responsibility.
Register a filtered content object with `put_content` before referring to it.
A reference's registered path and SHA-256 must match for a new event or draft.

M2 databases (v1) are checked, backed up with SQLite's backup API to a separate
owner-only `*.v1-*.backup`, and upgraded to v2 under a single write transaction.
The v1 data remains in place. `m3.sql` is the forward migration; version and
migration metadata are committed with the schema. A newer or inconsistent ledger
is rejected. Restore a backup only while the service is stopped, using a new
stream epoch.

## Events, routes and drafts

- `record_event(id, source, sender_id, raw_ref, dedupe_key, trust, *, group_id=None, thread_id=None)` inserts the
  event and its complete `event.received` stream item together. Same source/key,
  sender, trust, optional source context and filtered-content hash returns the original event without a
  second notification. Conflicting values raise `StoreError("CONFLICT")`.
- `set_event_processing(id, processing, *, triage=...)` commits processing,
  triage and the complete stream item together. Omit `triage` to preserve it;
  stages cannot move backward and existing triage cannot be erased.
- `route_event(id, route, *, links=(), processing=None)` commits one route,
  its links and notification. Its default processing is routed/pending. The
  same operation can be retried; changing its contents conflicts. For an
  automatically triggered route, use `admit_event_route` below instead.
- `link_event(id, link, *, link_key)` appends a later association exactly once.
  IDs in links are foreign-key checked; supplied bot/session/message triples
  must describe the same delivery.
- `save_event_draft(event_id, invocation_id, principal, target, action,
  arguments, *, effect, outcome, status, shadow, output_ref, decision_id=None,
  draft_key="default")` commits the Action, its first gate check, its event
  link and the notification together. The same event/draft key and contents
  return the original Action even if a retry proposes a new invocation ID;
  changed contents conflict. The caller must apply the action gate first.
- `list_events(after=0, limit=50, bot_id=None)` and
  `list_action_invocations(after=0, limit=50, event_id=None)` return paged
  `{items, next_after}`. `event_snapshot()` returns all events and the same
  transaction's `{epoch, high_watermark}`. The service must enforce read access.

`event.received` after an update contains the complete latest Event. The stream
and corresponding database change commit or roll back together. Only the outer
transaction has committed when these operations return to their caller; a nested
call must not be acknowledged before its outer transaction commits.

## Quota admission

`commit_event_quota(event_id, charge_id, charges)` expects a nonempty list of
unique buckets, each containing `scope`, `key`, `metric`, `period`, `timezone`,
`window_start`, nonnegative integer `maximum`, and positive integer `amount`.
The caller resolves valid bucket dimensions and windows; this method does not
configure limits or authorize recovery. The first use persists the bucket's
maximum; a later call with a different maximum conflicts. Trusted startup calls
`configure_limits({(scope, metric): maximum})` once to apply the new configuration
without clearing used values or trips. It returns
`{accepted, limits}`. Every applicable bucket is incremented together or none
is. A rejected charge persists tripped buckets, `limit.tripped` notifications,
and the event's limited status in the same transaction. Repeating the same
`event_id` and `charge_id` returns the original result; changed charges conflict.

For automatic routing use `admit_event_route(event_id, charge_id, charges,
route, *, links=(), processing=None)`. It commits the quota admission, route,
links and notifications together. If routing fails the charge is rolled back.
A successful admission is unique per event, including when retries use a new
charge ID; conflicting details fail. A rejected attempt is replayable by the
same charge ID, and a new attempt may use a new window and charge ID. Already
separately routed events cannot be admitted retroactively. `list_limits()` reads
the persisted buckets. It does not clear a trip or decide how limits reset.

## Actual usage after execution (E/F)

Use `record_event_usage(event_id, execution_id, charges)` only to account for
work that has already happened. It never admits, routes or starts work and has
no `accepted` result. Automatic starts still require `admit_event_route` (or
`commit_event_quota` for quota-only admission). E/F must not treat successful
accounting as permission to launch another execution, including after an overage.

`charges` has the same bucket fields as quota admission, with `amount` a
nonnegative actual integer or `None` when unknown. Supply every applicable
bucket, using the execution's original window and trusted bot/source/thread
bindings. Known zero is allowed only when the actual usage is zero. Unknown
usage must stay `None`; do not invent zero or omit its bucket. This is one final
report per execution, not an API for cumulative samples or reservations. Report
only additional usage not already charged at admission; charging the same tokens
in both methods counts them twice. Existing E `commit_usage` must use this method
for post-execution reports rather than the rejecting `commit_event_quota`.

All bucket increments, newly tripped states, `limit.tripped` stream items and the
report commit together. Actual usage may exceed a maximum and may be recorded
against an already tripped bucket. A known total reaching its maximum trips the
bucket; an existing trip stays latched. The Event's processing/route is preserved.
Recovery is explicit and owner-authorized; usage accounting never clears trips.

Keep `execution_id` stable and globally unique for the completed execution.
An identical report for that event/ID returns the original result without adding
usage or notifications. Changed charges or reuse under another event conflict.
The stored bucket maximum must match, just as for admission. Integer values and
totals must fit SQLite's signed 64-bit integer range.

The result is `{execution_id, charges, limits}`. Each returned charge preserves
`amount` (`null` for unknown) and adds `unknown: true/false`. Unknowns do not
increase `limits.used`, which is the sum of known charges, not proof of complete
usage. `list_event_usage(event_id)` reads the durable final reports in insertion
order, including unknowns; their `limits` are snapshots at reporting time.
`list_limits()` reads current totals. Replays and queries survive restart.
Reports reuse M3's `event_operations` ledger, so existing M3 v2 databases need
no schema change and M2 v1 databases use the existing in-place migration.

## Local action receipts

`start_local_action(invocation_id)` claims a queued, allowed local action: the
recheck and the move to `running` commit together. `finish_local_action(
invocation_id, status, *, output_ref=None)` records a local action's terminal
state with its receipt, which backend modules use instead of writing the row.
`succeeded` and `failed` require `running` and attach the registered content
Ref of the receipt (or None); `unknown` fences an invocation still `queued` or
`running` and carries no output. The final allow check, the output and the
status commit together, so a refused reference leaves the invocation `running`.
Repeating the same status with the same output returns the saved invocation
without another check; another status or output conflicts. Callers save the
receipt with the content layer first and fence a failed delivery with `unknown`.

## Plugin runtime

`register_plugin(id, manifest_hash, enabled=True, declared_permissions=...)`
binds the host-validated manifest's permission names to its hash. Existing M2
plugins and grants are preserved on upgrade, with unknown declarations represented
by `None`. The host must bind a verified declaration before treating any existing
grant as effective. Binding fails without changing existing data when a grant is
outside the declaration; an operator can explicitly revoke the conflicting
grants and retry. Omit `declared_permissions` only if the declaration is not yet
known. Re-registering a different hash or declaration conflicts.

`get_plugin_access(id)` returns the manifest hash, enablement, declared
permissions, grants and revision in one snapshot. `update_plugin_access(id,
expected_revision=N, enabled=..., grants=...)` atomically updates enablement
and/or grants, validates new grants against the bound declaration and increments
the revision; a stale revision conflicts. An empty grant list may revoke old
grants even before a legacy declaration is bound. The host must recheck access
for every request so that revocation takes effect immediately.

`set_plugin_runtime(id, state, reason=None)` and `get_plugin_runtime(id)` persist
and read runtime state and its optional reason. Runtime state is not an OS
sandbox or permission grant.

## Source threads and manual recovery

`event_thread(event_id)` returns `(key, started_at)`. With a thread identifier,
the key hashes the exact `(source, group_id or "", thread_id)` tuple; the first
committed event supplies its durable start time. Without it the key stays
`event-<id>`. Source context is stored in the existing operation ledger, returned
only when present, and conflicts on changed dedupe retries. It grants no trust,
authority or route bypass; the caller must authorize the source plugin first.

`reset_limits(scope, key, maximums, principal)` requires caller-verified owner
window authority. It accepts a tripped bucket or an existing bucket whose window
the service cannot verify. It rejects `USAGE_UNRECORDED` or unknown usage for
that bucket. It resets all that bucket's windows to zero using current
metric maxima. The reset and immutable audit response commit together in the
idempotency ledger (`@anpai-limits`, `INTERNAL`, `/limits/reset`), including actor,
time, bucket identity and all previous usage. No automatic reset is performed.
