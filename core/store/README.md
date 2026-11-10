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

- `record_event(id, source, sender_id, raw_ref, dedupe_key, trust)` inserts the
  event and its complete `event.received` stream item together. Same source/key,
  sender, trust and filtered-content hash returns the original event without a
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
configure limits or implement recovery controls. The first use persists the
bucket's maximum; a later call with a different maximum conflicts. It returns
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
