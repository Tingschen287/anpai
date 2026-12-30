from dataclasses import replace
import json
import os
from pathlib import Path
import select
import selectors
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from core.connectors import ConnectorError, LeaseGate
from core.connectors.acp import ACPConnector
from core.connectors.wiring import OPENCODE_EFFORTS


FAKE = r"""
import json
import os
from pathlib import Path
import sys
import threading
import time

assert sys.argv[1:] == ["acp"]
native = "synthetic-native"
behavior = Path("behavior").read_text() if Path("behavior").exists() else ""
config = {"model": "before-configure", "effort": "high", "mode": "plan"}
categories = {"model": "model", "effort": "thought_level", "mode": "mode"}

def frame(**event):
    return json.dumps(dict(jsonrpc="2.0", **event))

def emit(**event):
    print(frame(**event), flush=True)

def reply(ident, **result):
    emit(id=ident, result=result)

def options(values=None):
    return [dict(id=key, category=categories[key], currentValue=value)
            for key, value in (config if values is None else values).items()]

def notification(kind, **fields):
    return dict(method="session/update", params=dict(sessionId=native, update=dict(sessionUpdate=kind, **fields)))

def update(kind, **fields):
    emit(**notification(kind, **fields))

def wait_for_release():
    while not Path("finish").exists():
        time.sleep(.01)

def finish_when_released(ident):
    wait_for_release()
    reply(ident, stopReason="end_turn")

for line in sys.stdin:
    req = json.loads(line)
    method, params, ident = req.get("method"), req.get("params", {}), req.get("id")
    if method:
        with Path("calls.jsonl").open("a") as log:
            print(json.dumps([method, params if method != "session/prompt" else {}]), file=log)
    if method == "initialize":
        assert params["protocolVersion"] == 1
        reply(ident, protocolVersion=2 if behavior == "bad-version" else 1,
              agentCapabilities=dict(loadSession=behavior != "no-load",
                                     promptCapabilities=dict(image=behavior != "no-image")))
    elif method in ("session/new", "session/load"):
        assert not params["mcpServers"] and Path(params["cwd"]).resolve() == Path.cwd()
        if method == "session/load":
            assert params["sessionId"] == native
            update("agent_message_chunk", content=dict(type="text", text="old replay"))
            update("config_option_update", configOptions=options())
            reply(ident, configOptions=options())
        else:
            assert "sessionId" not in params
            reply(ident, sessionId=native, configOptions=options())
    elif method == "session/set_config_option":
        assert params["sessionId"] == native
        key, value = params["configId"], params["value"]
        assert key in config
        if behavior == "rpc-" + key:
            emit(id=ident, error=dict(code=-32602, message="private fixture diagnostic"))
            continue
        config[key] = "unconfirmed" if behavior == "wrong-" + key else value
        if key == "mode" and Path("hold-mode").exists():
            Path("native-ready").touch()
            wait_for_release()
        if behavior.startswith("reply-" + key + "-"):
            _, _, field, change = behavior.split("-")
            snapshot = config.copy()
            if change == "absent":
                del snapshot[field]
            else:
                snapshot[field] = "changed"
            reply(ident, configOptions=options(snapshot))
        elif behavior.startswith("notify-" + key + "-"):
            field = behavior.split("-")[-1]
            if field == "currentMode":
                event = notification("current_mode_update", currentModeId="plan")
            else:
                event = notification("config_option_update", configOptions=options({**config, field: "changed"}))
            response = frame(id=ident, result=dict(configOptions=options()))
            print(response + "\n" + frame(**event), flush=True)
        else:
            reply(ident, configOptions=options())
            if key == "mode" and behavior == "late-mode-notification":
                wait_for_release()
                update("current_mode_update", currentModeId="plan")
    elif method == "session/prompt":
        assert params["sessionId"] == native and config["mode"] == "build"
        if behavior == "echo-images":
            Path("received").write_text(json.dumps(params["prompt"]))
            for block in params["prompt"]:
                if block["type"] == "image":
                    update("agent_message_chunk", content=dict(type="text", text=block["data"]))
        Path("delivered").touch()
        prompt = ident
        update("agent_message_chunk", content=dict(type="text", text="ready"))
        if behavior in ("cancel", "wait"):
            if behavior == "wait":
                threading.Thread(target=finish_when_released, args=(prompt,), daemon=True).start()
            continue
        if behavior in ("abnormal-exit", "no-receipt"):
            sys.exit(7 if behavior == "abnormal-exit" else 0)
        update("tool_call", toolCallId="tool", status="pending")
        if behavior == "permission":
            emit(id="permission", method="session/request_permission", params=dict(
                sessionId=native, toolCall=dict(toolCallId="tool"), options=[
                    dict(kind="allow_once", optionId="allow"), dict(kind="reject_once", optionId="reject")]))
        elif behavior in ("fs/read_text_file", "terminal/create"):
            emit(id="client", method=behavior, params={})
        elif behavior == "late-tool-failure":
            reply(prompt, stopReason="end_turn")
            update("tool_call_update", toolCallId="tool", status="failed")
        else:
            update("tool_call_update", toolCallId="tool", status="failed" if behavior == "tool-failure" else "completed")
            if behavior == "tool-failure":
                update("agent_message_chunk", content=dict(type="text", text="Recovered answer"))
            reply(prompt, stopReason="end_turn", **({"usage": {"inputTokens": 9, "outputTokens": 2}}
                                                   if behavior == "tokens" else {}))
            update("usage_update", used=161, size=1048576)
            if behavior == "linger":
                Path("receipt-written").touch()
                wait_for_release()
    elif method == "session/cancel":
        assert ident is None and params == dict(sessionId=native)
        Path("cancelled").touch()
        reply(prompt, stopReason="cancelled")
    elif ident == "permission":
        assert req["result"]["outcome"] == dict(outcome="selected", optionId="reject")
        reply(prompt, stopReason="end_turn")
    elif ident == "client":
        assert req["error"]["code"] == -32601
        reply(prompt, stopReason="end_turn")
    else:
        raise AssertionError("unexpected ACP frame")
"""


def opencode_connector(gate, **options):
    return ACPConnector(gate, command=(sys.executable, "-u", "-c", FAKE), model="test-model",
                        resource_namespace="opencode", env_cli="opencode", model_mode="config_option",
                        mode_id="build", supported_efforts=OPENCODE_EFFORTS, **options)


class OpenCodeACPTests(unittest.TestCase):
    lease = dict(lease_id="window", generation=1, principal="owner")

    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.sequence = 0
        self.start_peer()

    def start_peer(self):
        self.gate = LeaseGate(lambda sid, **_: dict(resource_id=sid, can_write=True))
        self.cli = opencode_connector(self.gate, turn_timeout=4)
        self.session = self.cli.start("s", str(self.work), **self.lease)

    def send(self, behavior="", **kwargs):
        (self.work / "behavior").write_text(behavior)
        self.sequence += 1
        turn = self.cli.send(self.session, f"t{self.sequence}", "fixture input", **self.lease, **kwargs)

        def cleanup():
            if not turn.drained.is_set() and turn.process.poll() is None:
                turn.process.kill()
            turn.wait(5)

        self.addCleanup(cleanup)
        return turn

    def calls(self):
        return [json.loads(line) for line in (self.work / "calls.jsonl").read_text().splitlines()]

    def test_new_and_load_apply_configuration_in_order(self):
        self.session.model = "provider/requested-model"
        for effort in (None, "low", "medium", "high", "default"):
            with self.subTest(effort=effort):
                self.session.effort = effort
                turn = self.send()
                self.assertEqual(turn.wait(5), "succeeded")
                target = effort or "default"
                self.assertEqual(turn.actual_effort, target)
                events = list(turn.read(timeout=1))
                self.assertEqual([e["data"]["chunk"] for e in events if e["type"] == "session.output"], ["ready"])
                calls = self.calls()[-6:]
                open_method = "session/new" if effort is None else "session/load"
                self.assertEqual([method for method, _ in calls],
                                 ["initialize", open_method, *(["session/set_config_option"] * 3), "session/prompt"])
                self.assertEqual([params for _, params in calls[2:5]], [
                    dict(sessionId="synthetic-native", configId=key, value=value)
                    for key, value in (("model", self.session.model), ("effort", target), ("mode", "build"))])

    def test_argv_environment_and_native_namespace(self):
        parent = {"PATH": os.defpath, "HOME": str(self.work), "LC_CTYPE": "C",
                  "XDG_CONFIG_HOME": "config", "XDG_DATA_HOME": "data", "XDG_CACHE_HOME": "cache"}
        self.session.env["SYNTHETIC_UNRELATED"] = "fixture"
        kimi = ACPConnector(self.gate, model="fixture")
        kimi._bind("synthetic-native", "kimi-resource")
        with patch.dict(os.environ, {**parent, "KIMI_CODE_HOME": "kimi-home", "SYNTHETIC_KEY": "fixture"},
                        clear=True), patch("core.connectors.acp.subprocess.Popen", wraps=subprocess.Popen) as launch:
            self.assertEqual(self.send().wait(5), "succeeded")
        self.assertEqual(launch.call_args.args[0], [*self.cli.command, "acp"])
        self.assertEqual(launch.call_args.kwargs["env"], parent)
        self.assertEqual(self.gate.native_resources, {
            ("kimi", "synthetic-native"): "kimi-resource", ("opencode", "synthetic-native"): "s"})
        with self.assertRaisesRegex(ConnectorError, "CONFLICT"):
            self.cli._bind("synthetic-native", "another-resource")

    def test_configuration_failures_never_send_a_prompt(self):
        for key in ("model", "effort", "mode"):
            for failure, expected in (("wrong", "unknown"), ("rpc", "failed")):
                with self.subTest(key=key, failure=failure):
                    self.start_peer()
                    turn = self.send(f"{failure}-{key}")
                    self.assertEqual(turn.wait(5), expected)
                    self.assertTrue(turn.stopped)
                    self.assertFalse(turn.prompt_sent)
                    if failure == "rpc":
                        self.assertEqual(turn.receipt_payload["rpc_code"], -32602)
                        self.assertNotIn("private fixture diagnostic", str(list(turn.read(timeout=1))))
        self.assertFalse((self.work / "delivered").exists())

    def assert_config_rejected(self, behavior, with_images):
        self.start_peer()
        images = Mock() if with_images else None
        if images is not None:
            images.blocks.return_value = [{"type": "image", "mimeType": "image/png", "data": "fixture"}]
        turn = self.send(behavior, images=images)
        self.assertEqual(turn.wait(5), "failed" if with_images else "unknown")
        self.assertFalse(turn.prompt_sent)
        self.assertNotIn("session/prompt", [method for method, _ in self.calls()])
        if images is not None:
            images.reject.assert_called_once()

    def test_every_configuration_reply_confirms_the_locked_fields(self):
        cases = ["reply-model-effort-absent", "reply-effort-model-changed",
                 "reply-effort-mode-absent"]
        cases.extend(f"reply-mode-{field}-{change}" for field in ("model", "effort", "mode")
                     for change in ("absent", "changed"))
        for behavior in cases:
            for with_images in (False, True):
                with self.subTest(behavior=behavior, images=with_images):
                    self.assert_config_rejected(behavior, with_images)

    def test_configuration_notifications_revoke_the_pending_prompt(self):
        for behavior in ("notify-model-effort", "notify-effort-model", "notify-mode-model", "notify-mode-effort",
                         "notify-mode-mode", "notify-mode-currentMode"):
            for with_images in (False, True):
                with self.subTest(behavior=behavior, images=with_images):
                    self.assert_config_rejected(behavior, with_images)

    def test_mode_notification_readable_after_select_prevents_any_prompt_write(self):
        selector_type = selectors.DefaultSelector
        for with_images in (False, True):
            with self.subTest(images=with_images):
                self.start_peer()
                release = self.work / "finish"
                release.unlink(missing_ok=True)
                injected = threading.Event()
                session = self.session

                class LateNotificationSelector(selector_type):
                    def select(self, timeout=None):
                        ready = super().select(timeout)
                        turn = session.turn
                        if (turn.prompted and not injected.is_set()
                                and any(key.fileobj is turn.process.stdin for key, _ in ready)):
                            # Make stdout readable after select took its snapshot.
                            release.touch()
                            if not select.select([turn.process.stdout], [], [], 2)[0]:
                                raise AssertionError("peer did not send the mode notification")
                            injected.set()
                        return ready

                images = Mock() if with_images else None
                if images is not None:
                    images.blocks.return_value = [{"type": "image", "mimeType": "image/png", "data": "fixture"}]
                with patch.object(selectors, "DefaultSelector", LateNotificationSelector), \
                        patch.object(self.gate, "write", wraps=self.gate.write) as write:
                    turn = self.send("late-mode-notification", images=images)
                    self.assertEqual(turn.wait(5), "failed" if with_images else "unknown")
                self.assertTrue(injected.is_set())
                self.assertFalse(any(call.kwargs.get("check_running") for call in write.call_args_list))
                self.assertFalse(turn.prompt_sent)
                self.assertNotIn("session/prompt", [method for method, _ in self.calls()])
                if images is not None:
                    images.reject.assert_called_once()

    def test_version_resume_and_image_guards(self):
        for behavior, expected in (("bad-version", "unknown"), ("no-load", "failed"),
                                   ("no-image", "failed"), ("wrong-model", "failed")):
            with self.subTest(behavior=behavior):
                self.start_peer()
                self.session.native_id = "synthetic-native"
                images = Mock() if behavior in ("no-image", "wrong-model") else None
                turn = self.send(behavior, images=images)
                self.assertEqual(turn.wait(5), expected)
                self.assertFalse(turn.prompt_sent)
                if images is not None:
                    images.reject.assert_called_once()
                    images.blocks.assert_not_called()
        self.assertFalse((self.work / "delivered").exists())

    def test_prompt_keeps_acp_image_frame_checks(self):
        images = Mock()
        images.blocks.return_value = [{"type": "image", "mimeType": "image/png", "data": "fixture"}]
        self.session.native_id = "synthetic-native"
        turn = self.send(images=images)
        self.assertEqual(turn.wait(5), "succeeded")
        images.blocks.assert_called_once_with("acp", "fixture input")
        frame = json.loads(images.check_size.call_args.args[0])
        self.assertEqual(frame["params"]["prompt"], images.blocks.return_value)
        self.assertGreaterEqual(images.check.call_count, 3)

    def test_cancel_receipt_confirms_process_stop(self):
        turn = self.send("cancel")
        self.assertEqual(turn.events.get(timeout=4)["data"]["chunk"], "ready")
        self.cli.interrupt(self.session, require_delivery=True, **self.lease)
        self.assertEqual(turn.wait(5), "interrupted")
        self.assertTrue(turn.stopped)
        self.assertEqual(turn.stop_kind, "cancel_receipt")
        self.assertTrue((self.work / "cancelled").exists())

    def test_receipt_cleanup_refuses_to_signal_a_replaced_process_identity(self):
        process_info = self.cli._process_info
        checked = threading.Event()

        def replaced_identity(pid):
            info = process_info(pid)
            if (self.work / "receipt-written").exists():
                checked.set()
                return replace(info, started=(*info.started, 999))
            return info

        with patch.object(self.cli, "_process_info", side_effect=replaced_identity), \
                patch("core.connectors.acp.os.killpg") as signal_group:
            turn = self.send("linger")
            try:
                self.assertTrue(checked.wait(4))
            finally:
                (self.work / "finish").touch()
            self.assertEqual(turn.wait(5), "succeeded")
            self.assertTrue(turn.stopped)
            signal_group.assert_not_called()

    def test_unconfirmed_outcome_is_unknown(self):
        for behavior, code in (("abnormal-exit", "abnormal_exit"), ("no-receipt", "missing_receipt"),
                               ("", "process_cleanup_unconfirmed")):
            with self.subTest(behavior=behavior):
                self.start_peer()
                if not behavior:
                    self.enterContext(patch.object(self.cli, "_stopped", side_effect=OSError(
                        "synthetic stop check failure")))
                turn = self.send(behavior)
                self.assertEqual(turn.wait(5), "unknown")
                self.assertEqual(list(turn.read(timeout=1))[-1]["data"]["payload"]["code"], code)
                self.assertEqual(turn.stopped, bool(behavior))

    def test_permission_denials_settle_failed(self):
        for behavior in ("permission", "fs/read_text_file", "terminal/create"):
            with self.subTest(behavior=behavior):
                turn = self.send(behavior)
                self.assertEqual(turn.wait(5), "failed")
                self.assertEqual(turn.receipt_payload["code"], "tool_execution_failed")
                expected = {"toolCallId": "tool"} if behavior == "permission" else {"method": behavior}
                self.assertEqual(turn.receipt_payload["permission_denials"], [expected])

    def test_recovered_tool_failure_settles_succeeded(self):
        turn = self.send("tool-failure")
        self.assertEqual(turn.wait(5), "succeeded")
        events = [e["data"] for e in turn.read(timeout=1)]
        self.assertEqual(events[-1]["kind"], "done")
        self.assertEqual(turn.receipt_payload["failed_tool_calls"], ["tool"])
        self.assertEqual(turn.receipt_payload["permission_denials"], [])
        self.assertTrue(any(e.get("kind") == "tool_result" and e["payload"]["status"] == "failed"
                            for e in events))

    def test_late_tool_failure_settles_failed(self):
        turn = self.send("late-tool-failure")
        self.assertEqual(turn.wait(5), "failed")
        terminal = list(turn.read(timeout=1))[-1]["data"]
        self.assertEqual(terminal["kind"], "error")
        self.assertEqual(terminal["payload"]["code"], "tool_execution_failed")
        self.assertEqual(terminal["payload"]["failed_tool_calls"], ["tool"])
        self.assertEqual(terminal["payload"]["permission_denials"], [])

    def test_usage_separates_receipt_tokens_from_late_context(self):
        for behavior, tokens in (("", (None, None)), ("tokens", (9, 2))):
            with self.subTest(behavior=behavior):
                turn = self.send(behavior)
                self.assertEqual(turn.wait(5), "succeeded")
                usage = [e["data"]["payload"] for e in turn.read(timeout=1) if e["data"].get("kind") == "usage"]
                self.assertEqual(usage, [dict(input_tokens=tokens[0], output_tokens=tokens[1],
                                              context_used=161, context_size=1048576)])
