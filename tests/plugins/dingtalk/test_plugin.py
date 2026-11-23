import ast
import asyncio
import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from core.plugin_host import Authorization, PluginHost
from core.plugin_host.schema import validate_manifest

ROOT = Path(__file__).resolve().parents[3]
SOURCE = ROOT / "plugins" / "dingtalk"


def message(mid, text="hello", **extra):
    value = dict(message_id=mid, sender_id="user-1", group_id="group-1", thread_id="thread-1",
                 conversation_type="group", message_type="text", text=text)
    value.update(extra)
    return value


def write_lines(path, records):
    path.write_bytes(b"".join((json.dumps(x, ensure_ascii=False) + "\n").encode() for x in records))


def assert_synthetic_values_hidden(test, result, values):
    for value in values:
        test.assertNotIn(value, result.stdout)
        test.assertNotIn(value, result.stderr)


def install(root):
    directory = Path(root) / "dingtalk"
    directory.mkdir()
    for name in ("plugin.py", "mapping.py", "upstream.py"):
        shutil.copy(SOURCE / name, directory / name)
    manifest = json.loads((SOURCE / "manifest.json").read_text())
    manifest["run"] = [sys.executable, "plugin.py", "--adapter", "offline", "--input", "synthetic.ndjson"]
    (directory / "manifest.json").write_text(json.dumps(manifest))
    return directory


def load_upstream(directory):
    import importlib.util
    spec = importlib.util.spec_from_file_location("dingtalk_upstream", Path(directory) / "upstream.py")
    upstream = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(upstream)
    return upstream


class Peer:
    def __init__(self, directory, input_path="synthetic.ndjson"):
        self.directory = Path(directory)
        self.input_path = input_path
        self.process = None
        self.request_id = 0

    def start(self):
        self.process = subprocess.Popen(
            [sys.executable, "plugin.py", "--input", self.input_path], cwd=self.directory,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
        self.send("initialize", {"protocol_version": 1, "plugin_id": "dingtalk"})
        response = self.read()
        assert response["result"]["protocol_version"] == 1
        return self

    def send(self, method=None, params=None, **packet):
        if method is not None:
            self.request_id += 1
            packet = dict(jsonrpc="2.0", id=self.request_id, method=method, params=params or {})
        raw = json.dumps(packet, ensure_ascii=False).encode() + b"\n"
        self.process.stdin.write(raw)
        self.process.stdin.flush()

    def read(self):
        ready, _, _ = select.select([self.process.stdout], [], [], 3)
        if not ready:
            raise AssertionError("plugin response timed out")
        line = self.process.stdout.readline()
        if not line:
            raise AssertionError("plugin exited before response")
        return json.loads(line)

    def emit(self):
        packet = self.read()
        assert packet["method"] == "event.emit"
        return packet

    def accept(self, packet, accepted=True):
        self.send(jsonrpc="2.0", id=packet["id"], result={"accepted": accepted})

    def close(self):
        if self.process is None:
            return b""
        if self.process.poll() is None:
            self.process.kill()
        _, stderr = self.process.communicate(timeout=3)
        self.process = None
        return stderr


class MappingTests(unittest.TestCase):
    def test_manifest_and_dingtalk_field_mapping(self):
        manifest = json.loads((SOURCE / "manifest.json").read_text())
        self.assertEqual(validate_manifest(manifest)["capabilities_v1"]["event_sources"], ["dingtalk"])
        with tempfile.TemporaryDirectory() as tmp:
            plugin = install(tmp)
            write_lines(plugin / "synthetic.ndjson", [dict(
                msgId="stable-1", senderStaffId="staff-1", conversationId="chat-1",
                conversationType="2", msgtype="text", createAt=1762732800000,
                text={"content":"外部文字"})])
            peer = Peer(plugin).start()
            try:
                packet = peer.emit()
                self.assertEqual(packet["params"], {
                    "source": "dingtalk", "sender_id": "staff-1", "dedupe_key": "stable-1",
                    "raw_text": "外部文字", "group_id": "chat-1", "thread_id": "chat-1"})
            finally:
                stderr = peer.close()
            self.assertNotIn("外部文字".encode(), stderr)

    def test_source_context_is_bounded_and_optional(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("dingtalk_mapping", SOURCE / "mapping.py")
        mapping = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mapping)
        legacy = dict(message_id="legacy", sender_id="user-1", text="plain")
        self.assertEqual(mapping.map_message(legacy)["raw_text"], "plain")
        for value in ("", None, 1, "x" * 257):
            with self.subTest(value=value), self.assertRaises(ValueError):
                mapping.map_message(legacy | {"thread_id": value})
        mapped = mapping.map_message(message("context"))
        self.assertEqual((mapped["group_id"], mapped["thread_id"]), ("group-1", "thread-1"))

    def test_load_credentials_decodes_utf8_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin = install(tmp)
            path = plugin / "credentials.json"
            synthetic = {"app_key": "synthetic-key", "display_name": "合成凭据"}
            path.write_text(json.dumps(synthetic, ensure_ascii=False), encoding="utf-8")
            path.chmod(0o600)
            upstream = load_upstream(plugin)
            self.assertEqual(upstream.load_credentials(path), synthetic)

    def test_real_adapter_refuses_without_reading_disk_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin = install(tmp)
            path = plugin / "credentials.json"
            synthetic = {"app_key": "synthetic-key", "app_secret": "synthetic-secret"}
            path.write_text(json.dumps(synthetic))
            path.chmod(0o600)
            upstream = load_upstream(plugin)
            with mock.patch.object(upstream, "load_credentials") as load:
                with self.assertRaises(RuntimeError) as error:
                    upstream.RealUpstream()
            load.assert_not_called()
            self.assertEqual(str(error.exception), "真实钉钉上游尚未接入，拒绝启动")
            result = subprocess.run([sys.executable, "plugin.py", "--adapter", "real"], cwd=plugin,
                                    capture_output=True, text=True, timeout=3, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stderr, "dingtalk: 真实钉钉上游尚未接入，拒绝启动\n")
        self.assertEqual(result.stdout, "")
        assert_synthetic_values_hidden(self, result, synthetic.values())

    def test_real_adapter_rejects_malformed_utf8_without_echoing_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin = install(tmp)
            path = plugin / "credentials.json"
            path.write_bytes(b'{"app_key":"synthetic-key","app_secret":"synthetic-secret-\xff"}')
            path.chmod(0o600)
            upstream = load_upstream(plugin)
            with self.assertRaises(ValueError) as error:
                upstream.load_credentials(path)
            self.assertEqual(str(error.exception), "钉钉凭据必须是可读取的有效 UTF-8 JSON 对象，拒绝启动")
            result = subprocess.run([sys.executable, "plugin.py", "--adapter", "real"], cwd=plugin,
                                    capture_output=True, text=True, timeout=3, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stderr, "dingtalk: 真实钉钉上游尚未接入，拒绝启动\n")
        self.assertEqual(result.stdout, "")
        assert_synthetic_values_hidden(self, result, ("synthetic-key", "synthetic-secret-"))

    @unittest.skipUnless(hasattr(os, "mkfifo"), "requires POSIX FIFO")
    def test_real_adapter_rejects_fifo_without_blocking(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin = install(tmp)
            os.mkfifo(plugin / "credentials.json", 0o600)
            result = subprocess.run([sys.executable, "plugin.py", "--adapter", "real"], cwd=plugin,
                                    capture_output=True, text=True, timeout=1, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stderr, "dingtalk: 真实钉钉上游尚未接入，拒绝启动\n")
        self.assertEqual(result.stdout, "")

    def test_real_adapter_rejects_credentials_without_exact_0600(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin = install(tmp)
            path = plugin / "credentials.json"
            path.write_text(json.dumps({"app_key": "synthetic-key", "app_secret": "synthetic-secret"}))
            upstream = load_upstream(plugin)
            for mode in (0o644, 0o400, 0o601):
                with self.subTest(mode=oct(mode)):
                    path.chmod(mode)
                    with self.assertRaises(ValueError) as error:
                        upstream.load_credentials(path)
                    self.assertEqual(str(error.exception), "钉钉凭据文件权限必须正好为 0600，拒绝启动")
                    result = subprocess.run([sys.executable, "plugin.py", "--adapter", "real"], cwd=plugin,
                                            capture_output=True, text=True, timeout=3, check=False)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(result.stderr, "dingtalk: 真实钉钉上游尚未接入，拒绝启动\n")
                    self.assertEqual(result.stdout, "")
                    assert_synthetic_values_hidden(self, result, ("synthetic-key", "synthetic-secret"))

    def test_real_adapter_rejects_symlink_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin = install(tmp)
            target = Path(tmp) / "synthetic-target.json"
            target.write_text(json.dumps({"app_key": "synthetic-key"}))
            target.chmod(0o600)
            (plugin / "credentials.json").symlink_to(target)
            upstream = load_upstream(plugin)
            with self.assertRaises(ValueError) as error:
                upstream.load_credentials(plugin / "credentials.json")
            self.assertEqual(str(error.exception), "钉钉凭据必须是当前用户可读取的普通文件，拒绝启动")
            result = subprocess.run([sys.executable, "plugin.py", "--adapter", "real"], cwd=plugin,
                                    capture_output=True, text=True, timeout=3, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stderr, "dingtalk: 真实钉钉上游尚未接入，拒绝启动\n")
        self.assertEqual(result.stdout, "")
        assert_synthetic_values_hidden(self, result, ("synthetic-key",))


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.plugin = install(self.tmp.name)
        self.input = self.plugin / "synthetic.ndjson"
        self.cursor = self.plugin / "data" / "cursor.json"
        self.peers = []

    def tearDown(self):
        for peer in self.peers:
            peer.close()
        self.tmp.cleanup()

    def start(self, input_path="synthetic.ndjson"):
        peer = Peer(self.plugin, input_path).start()
        self.peers.append(peer)
        return peer

    def test_lost_acknowledgement_replays_and_only_ack_advances_cursor(self):
        write_lines(self.input, [message("m1", "first"), message("m2", "second")])
        first = self.start()
        lost = first.emit()
        first.close()  # Simulate a persisted event whose acknowledgement was lost.
        self.assertFalse(self.cursor.exists())

        second = self.start()
        replay = second.emit()
        self.assertEqual(replay["params"], lost["params"])
        second.accept(replay)
        following = second.emit()
        self.assertEqual(json.loads(self.cursor.read_text())["offset"],
                         len((json.dumps(message("m1", "first")) + "\n").encode()))
        self.assertEqual(following["params"]["dedupe_key"], "m2")
        second.accept(following)

        with self.input.open("ab") as stream:
            stream.write((json.dumps(message("m1", "first")) + "\n").encode())
            stream.write((json.dumps(message("m3", "third")) + "\n").encode())
            stream.flush()
        overlap = second.emit()
        self.assertEqual(overlap["params"]["dedupe_key"], "m1")
        second.accept(overlap)
        appended = second.emit()
        self.assertEqual(appended["params"]["dedupe_key"], "m3")
        second.accept(appended)
        second.send("shutdown")
        self.assertTrue(second.read()["result"]["accepted"])
        second.process.wait(timeout=3)
        self.assertEqual(json.loads(self.cursor.read_text())["offset"], self.input.stat().st_size)

    def test_rejection_stops_without_cursor_or_retry(self):
        write_lines(self.input, [message("m1", "not accepted")])
        peer = self.start()
        emitted = peer.emit()
        peer.accept(emitted, accepted=False)
        self.assertEqual(peer.process.wait(timeout=3), 1)
        self.assertFalse(self.cursor.exists())
        self.assertNotIn(b"not accepted", peer.close())

        restarted = self.start()
        self.assertEqual(restarted.emit()["params"], emitted["params"])

    def test_stdin_push_and_stderr_do_not_expose_body(self):
        peer = self.start("-")
        secret = "password=synthetic-secret"
        peer.send(**message("stdin-1", secret))
        emitted = peer.emit()
        self.assertEqual(emitted["params"]["dedupe_key"], "stdin-1")
        peer.accept(emitted)
        peer.send("shutdown")
        peer.read()
        peer.process.wait(timeout=3)
        self.assertNotIn(secret.encode(), peer.close())

    def test_invalid_input_does_not_log_external_text(self):
        write_lines(self.input, [{"text": "api_key=synthetic-only"}])
        peer = self.start()
        self.assertEqual(peer.process.wait(timeout=3), 1)
        self.assertNotIn(b"synthetic-only", peer.close())
        self.assertFalse(self.cursor.exists())


class HostTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.plugin = install(self.tmp.name)
        self.input = self.plugin / "synthetic.ndjson"
        write_lines(self.input, [message("m1", "one"), message("m2", "two", thread_id="chat-2")])
        self.received = asyncio.Queue()
        async def emit(pid, params, auth):
            self.received.put_nowait((pid, params, auth))
            return {"accepted": True}
        self.host = PluginHost(
            authorize=lambda _: Authorization(True, frozenset({"events.emit"}), frozenset({"dingtalk"})),
            emit=emit, timeout=1, stop_timeout=.2, backoff=10)

    async def asyncTearDown(self):
        await self.host.close()
        self.tmp.cleanup()

    async def test_real_host_initialize_emit_and_shutdown(self):
        self.assertFalse(self.host.discover(self.tmp.name))
        await self.host.start("dingtalk")
        first = await asyncio.wait_for(self.received.get(), 2)
        second = await asyncio.wait_for(self.received.get(), 2)
        self.assertEqual([x[1]["dedupe_key"] for x in (first, second)], ["m1", "m2"])
        self.assertEqual(first[0], "dingtalk")
        self.assertEqual(first[2].trust, "external")
        self.assertEqual(second[1]["thread_id"], "chat-2")
        self.assertEqual(second[1]["group_id"], "group-1")
        self.assertEqual(second[1]["raw_text"], "two")
        cursor = self.plugin / "data" / "cursor.json"
        async with asyncio.timeout(2):
            while not cursor.exists() or json.loads(cursor.read_text())["offset"] != self.input.stat().st_size:
                await asyncio.sleep(0)
        await self.host.stop("dingtalk")
        self.assertEqual(self.host.status("dingtalk")["state"], "stopped")


class DependencyTests(unittest.TestCase):
    def test_plugin_has_no_core_or_sqlite_dependency(self):
        for path in SOURCE.glob("*.py"):
            for node in ast.walk(ast.parse(path.read_text())):
                names = [x.name for x in node.names] if isinstance(node, ast.Import) else (
                    [node.module or ""] if isinstance(node, ast.ImportFrom) else [])
                self.assertFalse(any(name.split(".")[0] in ("core", "sqlite3", "sqlite") for name in names), path)

    def test_core_python_has_no_dingtalk_implementation_reference(self):
        for path in (ROOT / "core").rglob("*.py"):
            text = path.read_text().lower()
            self.assertNotIn("dingtalk", text, path)
            self.assertNotIn("钉钉", text, path)


if __name__ == "__main__":
    unittest.main()
