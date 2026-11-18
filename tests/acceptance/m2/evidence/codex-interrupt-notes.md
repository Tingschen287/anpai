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
