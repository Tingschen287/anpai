# Codex M2 interrupt probe

CLI 0.169.1; isolated synthetic work directory and XDG data directory; existing login; no App window. Three CLI calls before the change. Signals were sent to the CLI private process group. Only event names, statuses, timing and process identities are recorded; event bodies and stderr were discarded. PIDs are historical probe identities. `live_observed_before_probe_cleanup` is the observed descendant set after CLI exit and before the probe cleanup.

The continuous-output probe did not emit visible text before interruption; it is not evidence of interruption during streamed text.

## Raw sanitized observations

```jsonl
{"family":"codex","scenario":"stream","events":[{"type":"thread.started","after_signal":false},{"type":"item.completed","after_signal":false,"item":"error"},{"type":"item.completed","after_signal":false,"item":"error"},{"type":"item.completed","after_signal":false,"item":"error"},{"type":"turn.started","after_signal":false}],"signal_sent":true,"stream_seen":false,"sleep_pids":[],"returncode":1,"live_observed_before_probe_cleanup":[],"duration_s":15.03,"probe_cleanup_complete":true}
{"family":"codex","scenario":"command","events":[{"type":"thread.started","after_signal":false},{"type":"item.completed","after_signal":false,"item":"error"},{"type":"item.completed","after_signal":false,"item":"error"},{"type":"item.completed","after_signal":false,"item":"error"},{"type":"turn.started","after_signal":false},{"type":"item.completed","after_signal":false,"item":"agent_message"},{"type":"item.started","after_signal":true,"item":"command_execution","status":"in_progress"}],"signal_sent":true,"stream_seen":true,"sleep_pids":[59504],"returncode":1,"live_observed_before_probe_cleanup":[],"duration_s":17.16,"probe_cleanup_complete":true}
{"family":"codex","scenario":"natural","events":[{"type":"thread.started","after_signal":false},{"type":"item.completed","after_signal":false,"item":"error"},{"type":"item.completed","after_signal":false,"item":"error"},{"type":"item.completed","after_signal":false,"item":"error"},{"type":"turn.started","after_signal":false},{"type":"item.completed","after_signal":false,"item":"agent_message"},{"type":"turn.completed","after_signal":false}],"signal_sent":false,"stream_seen":true,"sleep_pids":[],"returncode":0,"live_observed_before_probe_cleanup":[],"duration_s":16.34,"probe_cleanup_complete":true}
```

## Connector replay after first implementation: calls 4–5

The follow-up is an uninterrupted natural turn in the same native session. `marker_recalled` verifies the retained context. `cleanup_actions` is recorded by instrumenting the connector methods.

```jsonl
{"family": "codex", "scenario": "command_interrupt", "call": 1, "command_pids": [75440], "signal_sent": true, "dispatch_error": null, "state": "interrupted", "session_state": "idle", "stopped": true, "drained": true, "stop_kind": "execution_stopped", "returncode": 1, "child_alive_after": [], "cleanup_actions": ["descendant_cleanup"], "native_events": {"('thread.started', None, None, 'before')": 1, "('item.completed', 'error', None, 'before')": 3, "('turn.started', None, None, 'before')": 1, "('item.started', 'command_execution', None, 'before')": 1}, "native_id_known": true, "fresh_after": false}
{"family": "codex", "scenario": "same_session_natural", "call": 2, "state": "succeeded", "session_state": "idle", "stopped": true, "drained": true, "returncode": 0, "native_id_unchanged": true, "marker_recalled": true, "cleanup_actions": [], "native_events": {"('thread.started', None, None, 'before')": 1, "('item.completed', 'error', None, 'before')": 3, "('turn.started', None, None, 'before')": 1, "('item.completed', 'agent_message', None, 'before')": 1, "('turn.completed', None, None, 'before')": 1}}
```

## Connector replay before FIFO correction: calls 6–7

The command child was identified from the process tree without feeding the connector sampler. The successful follow-up retained the marker, exited naturally, and invoked no cleanup.

```jsonl
{"family": "codex", "scenario": "command_interrupt", "call": 1, "command_pids": [93102], "signal_sent": true, "dispatch_error": null, "state": "interrupted", "session_state": "idle", "stopped": true, "drained": true, "stop_kind": "execution_stopped", "returncode": 1, "child_alive_after": [], "cleanup_actions": ["descendant_cleanup"], "native_events": {"('thread.started', None, None, 'before')": 1, "('item.completed', 'error', None, 'before')": 3, "('turn.started', None, None, 'before')": 1, "('item.started', 'command_execution', None, 'before')": 1}, "native_id_known": true, "fresh_after": false}
{"family": "codex", "scenario": "same_session_natural", "call": 2, "state": "succeeded", "session_state": "idle", "stopped": true, "drained": true, "returncode": 0, "native_id_unchanged": true, "marker_recalled": true, "cleanup_actions": [], "native_events": {"('thread.started', None, None, 'before')": 1, "('item.completed', 'error', None, 'before')": 3, "('turn.started', None, None, 'before')": 1, "('item.completed', 'agent_message', None, 'before')": 1, "('turn.completed', None, None, 'before')": 1}}
```

Total CLI/model invocations in this task: 8 / 8.

## Continuous-output retry: call 8

The probe waited for the first visible agent-message event before signalling. Codex emitted one completed message, followed after the signal by `turn.completed`, then exited 0. No incremental text event was observed, so this does not prove interruption during an incremental text stream. The observed process was stopped and no descendant remained.

```jsonl
{"family": "codex", "scenario": "stream", "events": [{"type": "thread.started", "after_signal": false}, {"type": "item.completed", "after_signal": false, "item": "error"}, {"type": "item.completed", "after_signal": false, "item": "error"}, {"type": "item.completed", "after_signal": false, "item": "error"}, {"type": "turn.started", "after_signal": false}, {"type": "item.completed", "after_signal": false, "item": "agent_message"}, {"type": "turn.completed", "after_signal": true}], "signal_sent": true, "stream_seen": true, "sleep_pids": [], "returncode": 0, "live_observed_before_probe_cleanup": [], "duration_s": 53.82, "probe_cleanup_complete": true}
```

After call 8, the shared finalizer gained an optional Grok FIFO cleanup callback; Codex does not supply that callback. Codex was not rerun after this change because all 8 calls had been used.

## R2 review rework: final-code replay

The work directory and XDG data/cache were synthetic and isolated; existing CLI authentication was used without inspection. Event sequences contain types, item types and signal phase only. Model names come from the native session record. No prompt, model response, credential or actual work path is retained.
Codex did not provide observable incremental body text during this replay; a completed item alone is not evidence of streaming interruption.

```jsonl
{"family":"codex","cli_version":"0.169.1","actual_models_from_native_session":["gpt-6-luna"],"native_session_id":"01a1ee70-f2af-7083-9f12-620fa824db1f","calls_this_round":3,"maximum_this_round":5}
{"state":"interrupted","session_state":"idle","stopped":true,"drained":true,"returncode":1,"stop_kind":"execution_stopped","cleanup_actions":["descendant_cleanup"],"native_events":[{"type":"thread.started","item":null,"phase":"before","count":1},{"type":"item.completed","item":"error","phase":"before","count":3},{"type":"turn.started","item":null,"phase":"before","count":1},{"type":"item.started","item":"command_execution","phase":"before","count":1}],"event_sequence":[{"type":"thread.started","item":null,"phase":"before"},{"type":"item.completed","item":"error","phase":"before"},{"type":"item.completed","item":"error","phase":"before"},{"type":"item.completed","item":"error","phase":"before"},{"type":"turn.started","item":null,"phase":"before"},{"type":"item.started","item":"command_execution","phase":"before"}],"scenario":"command_interrupt","command_child_observed":true,"interrupt_sent":true,"observed_processes":10,"live_observed_after":[],"incremental_text_at_interrupt":false}
{"state":"succeeded","session_state":"idle","stopped":true,"drained":true,"returncode":0,"stop_kind":null,"cleanup_actions":[],"native_events":[{"type":"thread.started","item":null,"phase":"before","count":1},{"type":"item.completed","item":"error","phase":"before","count":3},{"type":"turn.started","item":null,"phase":"before","count":1},{"type":"item.completed","item":"agent_message","phase":"before","count":1},{"type":"turn.completed","item":null,"phase":"before","count":1}],"event_sequence":[{"type":"thread.started","item":null,"phase":"before"},{"type":"item.completed","item":"error","phase":"before"},{"type":"item.completed","item":"error","phase":"before"},{"type":"item.completed","item":"error","phase":"before"},{"type":"turn.started","item":null,"phase":"before"},{"type":"item.completed","item":"agent_message","phase":"before"},{"type":"turn.completed","item":null,"phase":"before"}],"scenario":"same_session_natural","native_id_unchanged":true,"marker_recalled":true,"cleanup_called":false}
{"family":"codex","scenario":"incremental_text","calls":1,"native_id":"01a1ee71-afe2-74f0-8671-7e694c08d32d","incremental_observed":false,"interrupted_during_incremental":false,"state":"succeeded","stopped":true,"returncode":0,"native_events":[{"type":"thread.started","item":null,"phase":"before","count":1},{"type":"item.completed","item":"error","phase":"before","count":3},{"type":"turn.started","item":null,"phase":"before","count":1},{"type":"item.completed","item":"agent_message","phase":"before","count":1},{"type":"turn.completed","item":null,"phase":"before","count":1}],"actual_models_from_native_session":["gpt-6-luna"]}
```

## Round 3 connector replay

This replay preceded the final Claude-only behavior restoration. The shared code was subsequently adjusted; on Darwin its Codex/Grok stop decisions are equivalent, but the final source was not replayed after that adjustment because the two-call budget for this family was exhausted.

CLI 0.169.1; actual model from the native journal: gpt-6-luna; native session ID: `01a1eea9-711a-7051-a10d-b5dc67a24b8c`; calls: 2. The workspace and XDG data/cache were isolated, with synthetic input. No app window was opened. Event bodies were discarded.

```json
{"state":"interrupted","session_state":"idle","stopped":true,"drained":true,"returncode":1,"stop_kind":"execution_stopped","cleanup_actions":["descendant_cleanup"],"native_events":[{"type":"thread.started","item":null,"phase":"before","count":1},{"type":"item.completed","item":"error","phase":"before","count":3},{"type":"turn.started","item":null,"phase":"before","count":1},{"type":"item.started","item":"command_execution","phase":"before","count":1}],"event_sequence":[{"type":"thread.started","item":null,"phase":"before"},{"type":"item.completed","item":"error","phase":"before"},{"type":"item.completed","item":"error","phase":"before"},{"type":"item.completed","item":"error","phase":"before"},{"type":"turn.started","item":null,"phase":"before"},{"type":"item.started","item":"command_execution","phase":"before"}],"scenario":"command_interrupt","command_child_observed":true,"interrupt_sent":true,"observed_processes":10,"live_observed_after":[],"incremental_text_at_interrupt":false}
{"state":"succeeded","session_state":"idle","stopped":true,"drained":true,"returncode":0,"stop_kind":null,"cleanup_actions":[],"native_events":[{"type":"thread.started","item":null,"phase":"before","count":1},{"type":"item.completed","item":"error","phase":"before","count":3},{"type":"turn.started","item":null,"phase":"before","count":1},{"type":"item.completed","item":"agent_message","phase":"before","count":1},{"type":"turn.completed","item":null,"phase":"before","count":1}],"event_sequence":[{"type":"thread.started","item":null,"phase":"before"},{"type":"item.completed","item":"error","phase":"before"},{"type":"item.completed","item":"error","phase":"before"},{"type":"item.completed","item":"error","phase":"before"},{"type":"turn.started","item":null,"phase":"before"},{"type":"item.completed","item":"agent_message","phase":"before"},{"type":"turn.completed","item":null,"phase":"before"}],"scenario":"same_session_natural","native_id_unchanged":true,"marker_recalled":true,"cleanup_called":false}
```

## Round 3 regression and limitation record

All reversal checks below ran in an isolated temporary copy; only synthetic test processes were signalled.

- Disable the session-snapshot lookup: `test_unrelated_unreadable_process_does_not_block_interrupt_or_settlement` fails in all three connector subtests. The same-session foreign-user orphan regressions remain enabled. On the current macOS host, `ps` returned zero for the current process's session field, so its fallback cannot distinguish an unreadable unrelated session safely; Linux snapshot behavior was tested with synthetic `ps` output only.
- Disable `confirm_forced_interrupt`: both connectors' `test_08_ignored_interrupt_force_killed_and_confirmed_stopped` fail. Natural-timeout tests still require `unknown`.
- Under light CPU load, `test_identity_read_error_before_signal_keeps_running` did not reproduce the reported `unknown` in 500 iterations. An earlier run exposed a separate empty PID marker race after 109 attempts; a deterministic temporary test passes with the fix and errors when the marker-reading change is reverted. The original assertion remains strict and now records sampling and cleanup diagnostics.
- Remove Grok's journal-link and event-ID checks: `test_session_journal_rejects_links_to_another_session` and `test_event_with_other_session_id_cannot_confirm_resume` report nine failures.
- Disable `verify_abnormal_descendants`: both `test_crashed_cli_with_live_group_child_blocks_explicit_resume` cases and `test_natural_crash_requires_observed_detached_child_to_stop` fail.
- FIFO retention remains a stop-loss limitation. The temporary tests `test_late_reader_closure_reclaims_fifo_without_another_send` and `test_service_exit_does_not_turn_prefix_into_complete_input` both fail with the current implementation; the proposed independent holder can live indefinitely if a reader never exits.

`test_claude_keeps_prior_foreign_user_session_protection` passes on `0746a8e` and this branch, but fails on `origin/main`, which excludes the foreign-user member. The inherited protection and strict equivalence to main cannot both hold in that case.
