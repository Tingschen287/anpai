# Shadow action gate

M3 only records verdicts and drafts. This package cannot execute an action; even
`plugin_gate` always returns false. The caller must not invoke a plugin on an
external `allow`. Default registration contains only the existing core `notify`
shadow action; unknown registrations and unknown rules deny.

## Service integration (F)

- Construct `ActionGate(catalog, secrets=(), probe=None)` from trusted startup
  configuration, and `bind_gate(store, gate)` before accepting requests. A catalog
  key is `(kind, plugin_id_or_None, action)` and its value is `{effect, outcome,
  parameters}`; `parameters` is a previously validated action JSON Schema. The
  registered effect and rule must come from the trusted service policy, not an
  event, request body or plugin declaration. `set_outcome(key, outcome)` is for
  trusted configuration only; it is not a client endpoint.
- `evaluate(request, path=(plugin_id, action), declared_effect=...)` returns
  `effect/outcome/status/shadow/executed`. Pass the actual authenticated plugin
  path and its declaration on plugin calls. A mismatch, extra input fields or an
  unregistered action denies. Do not treat a shadow allow as an execution permit.
- `record_action(store, principal, request, decision_id=..., path=...,
  declared_effect=...)` saves a registered invocation and its initial gate check.
  For `decision`, F must first create an open Decision bound to the identical
  filtered action. Wrap client writes in the service's idempotency transaction;
  this method itself generates a fresh invocation ID. A denial or malformed
  input never becomes a permit.
- `save_draft(store, event_id, principal, request, text, save_content, ...)`
  filters the draft and argument values, then calls `save_content(filtered_text,
  principal)`. This callback must durably save and register content and return its
  `{path, sha256}`; `core.backend.sessions.save_text` can be wrapped for this. The
  event, Action, first check and link are saved by `save_event_draft`. Use the same
  `draft_key` and content on retry. Never send the draft automatically. F must
  authenticate principals and content ownership and apply any additional configured
  secret filters. Pass synthetic material only during M3.
- Existing signed answers already call `core.backend.gate.record_decision_gate` in
  their transaction. It reads the current store-bound gate and records a new check;
  a rejected, expired, unbound or unregistered action cannot become an approval.
  It never marks a Decision executed. Policy changes must use the same gate object.
- `probe.reached('draft_committed')` is called after the draft's outermost commit.
  If a probe is supplied while a surrounding store transaction is open, the call
  fails before writing. If F wraps it in a larger HTTP idempotency transaction,
  omit this probe and fire the hook only after that outer transaction commits.

Event text is never consulted by the policy. External-session isolation and the
HTTP/WS endpoints are F's responsibility, not provided by this package.
