from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import contextlib
import io
import json
import os
from pathlib import Path
import socket
import stat
import tempfile
import threading
import time
import unittest

import read_service
from read_service import ProjectCtlClient, ReadServer, ReadServiceError


# attempt 7 曾有的调试开关名；attempt 8 起已删除，设置它也不得改变 stderr。
READ_DEBUG_ENV = "PROJECTCTL_READ_DEBUG"


class ReadServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        # 先去掉旧调试开关；个别测试显式设置它，验证仍然零命中。
        previous_debug = os.environ.pop(READ_DEBUG_ENV, None)
        if previous_debug is not None:
            self.addCleanup(os.environ.__setitem__, READ_DEBUG_ENV, previous_debug)
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.log = self.root / "calls.jsonl"
        self.projectctl = self.root / "fake_projectctl.py"
        self.projectctl.write_text(
            """import json
import sys
from pathlib import Path

log = Path(%r)
with log.open('a', encoding='utf-8') as handle:
    handle.write(json.dumps(sys.argv[1:]) + '\\n')
if 'read-file' in sys.argv and 'bad' in sys.argv:
    print(json.dumps({'ok': False, 'error': 'synthetic read failure'}))
    raise SystemExit(1)
if 'read-file' in sys.argv and 'coded' in sys.argv:
    print('raw detail SYNTH_SECRET_9f3a', file=sys.stderr)
    print(json.dumps({'ok': False, 'error': 'node_not_found: leaked SYNTH_SECRET_9f3a'}))
    raise SystemExit(1)
if 'read-file' in sys.argv and 'garbled' in sys.argv:
    print('raw detail SYNTH_SECRET_9f3a', file=sys.stderr)
    print('not json SYNTH_SECRET_9f3a')
    raise SystemExit(1)
if 'read-file' in sys.argv and 'uncoded' in sys.argv:
    print(json.dumps({'ok': False, 'error': 'SYNTH_SECRET_9f3a: not a code we know'}))
    raise SystemExit(1)
print(json.dumps({'ok': True, 'result': {'argv': sys.argv[1:]}}))
"""
            % str(self.log),
            encoding="utf-8",
        )
        self.client = ProjectCtlClient(str(self.projectctl), timeout=5)
        self.socket_path = self.root / "read.sock"
        self.server = ReadServer(str(self.socket_path), self.client)
        os.chmod(self.socket_path, 0o600)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.temporary.cleanup()

    def request(self, value: dict) -> dict:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(5)
            connection.connect(str(self.socket_path))
            connection.sendall(json.dumps(value).encode("utf-8") + b"\n")
            response = connection.makefile("rb").readline()
        return json.loads(response)

    def calls(self) -> list:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def test_health_and_socket_are_local_and_owner_only(self) -> None:
        response = self.request({"op": "health"})
        self.assertTrue(response["ok"])
        self.assertEqual(response["result"]["status"], "ok")
        self.assertEqual(self.server.socket.family, socket.AF_UNIX)
        self.assertEqual(stat.S_IMODE(self.socket_path.stat().st_mode), 0o600)
        self.assertEqual(self.calls(), [])

    def test_read_operations_forward_only_to_read_subcommands(self) -> None:
        project = "/synthetic/project"
        requests = [
            {"op": "project", "project": project},
            {"op": "node", "project": project, "node_id": "n001"},
            {"op": "node_directory", "project": project},
            {"op": "events", "project": project, "cursor": "evt_1", "limit": 2},
            {"op": "file", "project": project, "path": "evidence/note.txt"},
        ]
        responses = [self.request(request) for request in requests]
        self.assertTrue(all(response["ok"] for response in responses))
        commands = [call[call.index("--format") + 2] for call in self.calls()]
        self.assertEqual(
            commands,
            ["read-project", "read-node", "read-node-directory", "read-events", "read-file"],
        )
        self.assertIn("--cursor", self.calls()[3])
        self.assertEqual(self.calls()[4][-2:], ["read-file", "evidence/note.txt"])

    def test_node_directory_forwards_only_the_read_subcommand(self) -> None:
        """n081：node_directory 只转发 read-node-directory，请求里多带的键（node_id、path、
        写命令名）不进 projectctl 参数。"""
        response = self.request(
            {
                "op": "node_directory",
                "project": "/synthetic/project",
                "node_id": "n001",
                "path": "../escape",
                "command": "submit",
            }
        )
        self.assertTrue(response["ok"])
        call = self.calls()[-1]
        self.assertEqual(call[call.index("--format") + 2 :], ["read-node-directory"])
        self.assertNotIn("submit", call)
        self.assertNotIn("../escape", call)
        missing = self.request({"op": "node_directory"})
        self.assertEqual(missing["error"], "argument_invalid")
        self.assertEqual(len(self.calls()), 1)

    def test_write_and_unknown_operations_are_rejected_without_calling_projectctl(self) -> None:
        for operation in (
            "start", "submit", "review", "write", "text", "amend", "block", "resume", "fail",
            "init", "node-directory", "read-node-directory", "nodes", None,
        ):
            response = self.request({"op": operation, "project": "/synthetic/project"})
            self.assertEqual(
                response,
                {"ok": False, "error": "unsupported_operation", "message": "unsupported read operation"},
            )
        self.assertEqual(self.calls(), [])

    def test_projectctl_error_is_returned_clearly(self) -> None:
        response = self.request({"op": "file", "project": "/synthetic/project", "path": "bad"})
        self.assertEqual(
            response, {"ok": False, "error": "projectctl_failed", "message": "projectctl read failed"}
        )

    def test_errors_carry_only_fixed_codes_never_input_or_projectctl_text(self) -> None:
        marker = "SYNTH_SECRET_9f3a"
        coded = self.request({"op": "file", "project": "/synthetic/project", "path": "coded"})
        self.assertEqual(coded["error"], "node_not_found")
        uncoded = self.request({"op": "file", "project": "/synthetic/project", "path": "uncoded"})
        self.assertEqual(uncoded["error"], "projectctl_failed")
        responses = [coded, uncoded]
        for request in (
            {"op": marker, "project": marker},
            {"op": "node", "project": marker, "node_id": 7},
            {"op": "events", "project": marker, "limit": marker},
        ):
            responses.append(self.request(request))
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(5)
            connection.connect(str(self.socket_path))
            connection.sendall(b"{not json " + marker.encode() + b"\n")
            responses.append(json.loads(connection.makefile("rb").readline()))
        for response in responses:
            self.assertFalse(response["ok"])
            self.assertEqual(set(response), {"ok", "error", "message"})
            self.assertNotIn(marker, json.dumps(response))

    def _error_requests_with_marker(self, marker: str) -> list[dict]:
        responses = []
        for path in ("coded", "uncoded", "garbled", "bad"):
            responses.append(self.request({"op": "file", "project": "/synthetic/" + marker, "path": path}))
        for request in (
            {"op": marker, "project": marker},
            {"op": "node", "project": marker, "node_id": 7},
            {"op": "events", "project": marker, "limit": marker},
        ):
            responses.append(self.request(request))
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(5)
            connection.connect(str(self.socket_path))
            connection.sendall(b"{not json " + marker.encode() + b"\n")
            responses.append(json.loads(connection.makefile("rb").readline()))
        return responses

    def test_service_stderr_carries_only_fixed_codes_by_default(self) -> None:
        """R15：服务 stderr 默认只写固定错误码，不转写 projectctl stderr、异常文本或请求内容。"""
        marker = "SYNTH_SECRET_9f3a"
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            responses = self._error_requests_with_marker(marker)
            # 处理线程里逃出 handle() 的异常（socketserver.handle_error）也只写固定码。
            try:
                raise RuntimeError(marker)
            except RuntimeError:
                self.server.handle_error(None, None)
            read_service.log_code(marker)
        for response in responses:
            self.assertFalse(response["ok"])
            self.assertNotIn(marker, json.dumps(response))
        captured = stderr.getvalue()
        self.assertNotIn(marker, captured)
        self.assertNotIn("/synthetic", captured)
        lines = captured.splitlines()
        self.assertTrue(lines)
        for line in lines:
            self.assertRegex(line, r"^read service error: [a-z_]+$")
        self.assertIn("read service error: node_not_found", lines)
        self.assertIn("read service error: projectctl_invalid_response", lines)

    def test_service_stderr_stays_fixed_codes_with_old_debug_switch_set(self) -> None:
        """R15（attempt 8）：设置旧调试开关 PROJECTCTL_READ_DEBUG=1 后，同一组请求的服务
        stderr 仍零命中、每行都是固定码；服务不收集 projectctl 的 stderr。"""
        marker = "SYNTH_SECRET_9f3a"
        os.environ[READ_DEBUG_ENV] = "1"
        self.addCleanup(os.environ.pop, READ_DEBUG_ENV, None)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            responses = self._error_requests_with_marker(marker)
            try:
                raise RuntimeError(marker)
            except RuntimeError:
                self.server.handle_error(None, None)
        for response in responses:
            self.assertNotIn(marker, json.dumps(response))
        captured = stderr.getvalue()
        self.assertNotIn(marker, captured)
        self.assertNotIn("/synthetic", captured)
        for line in captured.splitlines():
            self.assertRegex(line, r"^read service error: [a-z_]+$")
        source = Path(read_service.__file__).read_text(encoding="utf-8")
        self.assertNotIn(READ_DEBUG_ENV, source)
        self.assertNotIn("subprocess.PIPE if", source)

    def test_invalid_limits_and_cursor_combination_are_rejected(self) -> None:
        requests = [
            {"op": "events", "project": "/synthetic/project", "limit": 0},
            {"op": "events", "project": "/synthetic/project", "limit": True},
            {"op": "events", "project": "/synthetic/project", "cursor": "a", "before": "b"},
            {"op": "file", "project": "/synthetic/project", "path": ""},
            {"op": "file", "project": "/synthetic/project", "path": 7},
        ]
        for request in requests:
            self.assertFalse(self.request(request)["ok"])
        self.assertEqual(self.calls(), [])

    def test_burst_connections_have_bounded_workers_and_large_backlog(self) -> None:
        self.assertGreaterEqual(self.server.request_queue_size, 32)
        with ThreadPoolExecutor(max_workers=32) as executor:
            responses = list(executor.map(lambda _: self.request({"op": "health"}), range(32)))
        self.assertTrue(all(response["ok"] for response in responses))
        self.assertEqual(self.calls(), [])

    def test_slow_connection_times_out_and_releases_capacity(self) -> None:
        socket_path = self.root / "limited.sock"
        server = ReadServer(
            str(socket_path), self.client, max_connections=1, connection_read_timeout=0.2
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        slow = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            slow.settimeout(2)
            slow.connect(str(socket_path))
            slow.sendall(b'{"op":"he')
            time.sleep(0.05)
            # 容量拒绝在 accept 时立即回一行错误并关闭连接。客户端先读、不先写：
            # 先写会和服务端关闭竞争（S7：BrokenPipeError），读则确定性拿到这一行。
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as extra:
                extra.settimeout(2)
                extra.connect(str(socket_path))
                busy = json.loads(extra.makefile("rb").readline())
            self.assertFalse(busy["ok"])
            self.assertEqual(busy["error"], "capacity_reached")
            timeout = json.loads(slow.makefile("rb").readline())
            self.assertEqual(
                timeout, {"ok": False, "error": "request_timeout", "message": "request read timed out"}
            )
            healthy = self.request({"op": "health"})
            self.assertTrue(healthy["ok"])
        finally:
            slow.close()
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_missing_projectctl_fails_before_start(self) -> None:
        with self.assertRaises(ReadServiceError):
            ProjectCtlClient(str(self.root / "missing.py"))


class DispatchEffortReadTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.projectctl = self.root / "fake_projectctl.py"
        self.projectctl.write_text("import json,sys\nprint(json.dumps({'ok': True, 'result': {}}))\n", encoding="utf-8")
        self.log = self.root / "calls.jsonl"
        self.state = self.root / "state"
        self.state.mkdir()
        reason = "REASON_MARKER_n076_9f3a 要逐小时推演"
        self.reason = reason
        (self.state / "ledger.tsv").write_text(
            "ts\trole\texecutor\tmodel\tstatus\texit\tseconds\tinput_tokens\toutput_tokens\tout_dir\t"
            "effort\teffort_default\teffort_adjustment\teffort_reason\teffective_tier\tcapability_tier\n"
            "2026-11-02T00:00:00+00:00\treview\tcodex-review\tgpt-6.1-sol\tok\t0\t3\t\t\t"
            "/secret/out-dir\t最高\t中\tup\t" + reason + "\tfrontier\tbalanced\n",
            encoding="utf-8",
        )
        (self.state / "prefix-secret.txt").write_text("PREFIX_SECRET_SHOULD_NOT_LEAK", encoding="utf-8")
        routing = {
            "executors": {
                "codex-review": {
                    "model": "gpt-6.1-sol",
                    "tier": "balanced",
                    "prefix": "PREFIX_SECRET_SHOULD_NOT_LEAK",
                    "argv": ["codex", "exec", "{prompt}"],
                    "reasoning": {"default": "中", "min": "低", "max": "最高"},
                },
                "kimi-k3.1-pro": {
                    "model": "kimi-code/k3.1-pro",
                    "argv": ["kimi", "-p", "{prompt}"],
                    "prefix": "PREFIX_SECRET_SHOULD_NOT_LEAK",
                },
                "haiku": {
                    "model": "claude-haiku-4-5",
                    "tier": "economy",
                    "argv": ["claude", "-p", "{prompt}"],
                    "reasoning": {"default": "更高", "min": "低", "max": "最高"},
                },
                "opus46": {
                    "model": "claude-opus-4-6",
                    "tier": "balanced",
                    "argv": ["claude", "-p", "{prompt}"],
                    "reasoning": {"default": "高", "min": "低", "max": "最高"},
                },
                "unknown-model": {
                    "model": "claude-not-listed",
                    "tier": "economy",
                    "argv": ["claude", "-p", "{prompt}"],
                    "reasoning": {"default": "中", "min": "低", "max": "高"},
                },
            }
        }
        self.routing = self.root / "routing.json"
        self.routing.write_text(json.dumps(routing), encoding="utf-8")
        catalog = {
            "values": ["低", "中", "高", "更高", "最高"],
            "families": {
                "codex": {
                    "open": True,
                    "label": "Codex",
                    "argv": {
                        "低": ["--config", "model_reasoning_effort=low"],
                        "中": ["--config", "model_reasoning_effort=medium"],
                        "高": ["--config", "model_reasoning_effort=high"],
                        "更高": ["--config", "model_reasoning_effort=xhigh"],
                        "最高": ["--config", "model_reasoning_effort=max"],
                    },
                },
                "grok": {"open": False, "label": "Grok", "note": "不开放"},
                "kimi": {"open": False, "label": "Kimi Code", "note": "不支持"},
                "claude": {
                    "open": True,
                    "label": "Claude Code",
                    "argv": {
                        "低": ["--effort", "low"],
                        "中": ["--effort", "medium"],
                        "高": ["--effort", "high"],
                        "更高": ["--effort", "xhigh"],
                        "最高": ["--effort", "max"],
                    },
                },
            },
            "models": {
                "sources": [
                    {
                        "family": "claude",
                        "version": "model-config.md 存档 2026-10-27，sha256 dc68a8ca89a4824b",
                        "ref": "4.eval/results/n070_dispatch_capability_design/research/raw/claude/model-config.md",
                        "rule": "表里没列出的模型不支持 effort",
                    }
                ],
                "entries": {
                    "gpt-6.1-sol": ["低", "中", "高", "更高", "最高"],
                    "claude-haiku-4-5": [],
                    "claude-opus-4-6": ["低", "中", "高", "最高"],
                },
            },
        }
        self.catalog = self.root / "effort_catalog.json"
        self.catalog.write_text(json.dumps(catalog), encoding="utf-8")
        self.socket_path = self.root / "read.sock"
        self.server = ReadServer(
            str(self.socket_path),
            ProjectCtlClient(str(self.projectctl), timeout=5),
            dispatch_state=str(self.state),
            dispatch_routing=str(self.routing),
            dispatch_catalog=str(self.catalog),
        )
        os.chmod(self.socket_path, 0o600)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.temporary.cleanup()

    def request(self, value: dict) -> dict:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(5)
            connection.connect(str(self.socket_path))
            connection.sendall(json.dumps(value).encode("utf-8") + b"\n")
            return json.loads(connection.makefile("rb").readline())

    def test_returns_effort_fields_and_hides_reason_text(self) -> None:
        response = self.request({"op": "dispatch_effort", "limit": 10})
        self.assertTrue(response["ok"])
        body = json.dumps(response, ensure_ascii=False)
        self.assertNotIn(self.reason, body)
        self.assertNotIn("PREFIX_SECRET_SHOULD_NOT_LEAK", body)
        self.assertNotIn("/secret/out-dir", body)
        self.assertNotIn("projectctl", body)
        run = response["result"]["runs"][0]
        self.assertEqual(run["effort"], "最高")
        self.assertEqual(run["default_effort"], "中")
        self.assertEqual(run["adjustment"], "up")
        self.assertEqual(run["effective_tier"], "frontier")
        self.assertEqual(run["capability_tier"], "balanced")
        self.assertEqual(run["reason"]["chars"], len(self.reason))
        import hashlib
        self.assertEqual(run["reason"]["sha256"], hashlib.sha256(self.reason.encode()).hexdigest())
        codex = response["result"]["value_tables"]["codex"]
        self.assertTrue(codex["open"])
        self.assertEqual(codex["values"][-1]["argv"], ["--config", "model_reasoning_effort=max"])
        self.assertFalse(response["result"]["value_tables"]["grok"]["open"])
        self.assertEqual(response["result"]["value_tables"]["grok"]["values"], [])
        review = next(item for item in response["result"]["executors"] if item["name"] == "codex-review")
        self.assertEqual(review["values"], ["低", "中", "高", "更高", "最高"])
        self.assertEqual(review["default"], "中")
        kimi = next(item for item in response["result"]["executors"] if item["name"] == "kimi-k3.1-pro")
        self.assertFalse(kimi["adjustable"])
        self.assertEqual(kimi["values"], [])
        haiku = next(item for item in response["result"]["executors"] if item["name"] == "haiku")
        self.assertEqual(haiku["model_values"], [])
        self.assertEqual(haiku["values"], [])
        self.assertFalse(haiku["adjustable"])
        self.assertNotIn("更高", haiku["values"])
        opus46 = next(item for item in response["result"]["executors"] if item["name"] == "opus46")
        self.assertEqual(opus46["values"], ["低", "中", "高", "最高"])
        self.assertNotIn("更高", opus46["values"])
        self.assertTrue(opus46["adjustable"])
        unknown = next(item for item in response["result"]["executors"] if item["name"] == "unknown-model")
        self.assertIsNone(unknown["model_values"])
        self.assertEqual(unknown["values"], [])
        self.assertFalse(unknown["adjustable"])
        source = response["result"]["model_support"]["sources"][0]
        self.assertIn("2026-10-27", source["version"])
        self.assertIn("model-config.md", source["ref"])
        self.assertEqual(response["result"]["model_support"]["entries"]["claude-haiku-4-5"], [])
        self.assertFalse(self.log.exists())

    def test_catalog_without_model_table_is_invalid(self) -> None:
        catalog = json.loads(self.catalog.read_text(encoding="utf-8"))
        catalog.pop("models")
        bare = self.root / "bare-catalog.json"
        bare.write_text(json.dumps(catalog), encoding="utf-8")
        with self.assertRaises(ReadServiceError) as caught:
            read_service.dispatch_effort_view(str(self.state), str(self.routing), str(bare), 10)
        self.assertEqual(caught.exception.code, "dispatch_invalid")

    def test_request_cannot_choose_a_path(self) -> None:
        response = self.request({"op": "dispatch_effort", "path": str(self.root / "other.json")})
        self.assertFalse(response["ok"])
        self.assertEqual(response["error"], "argument_invalid")
        self.assertNotIn(str(self.root), json.dumps(response))


class DispatchEffortUnconfiguredTests(unittest.TestCase):
    def test_unconfigured_dispatch_effort_is_rejected(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        root = Path(temporary.name)
        projectctl = root / "fake_projectctl.py"
        projectctl.write_text("import json\nprint(json.dumps({'ok': True, 'result': {}}))\n", encoding="utf-8")
        log = root / "calls.jsonl"
        projectctl.write_text(
            "import json,sys\nfrom pathlib import Path\n"
            f"Path({str(log)!r}).open('a').write('called\\n')\n"
            "print(json.dumps({'ok': True, 'result': {}}))\n",
            encoding="utf-8",
        )
        socket_path = root / "read.sock"
        server = ReadServer(str(socket_path), ProjectCtlClient(str(projectctl), timeout=5))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(5)
                connection.connect(str(socket_path))
                connection.sendall(b'{"op":"dispatch_effort"}\n')
                response = json.loads(connection.makefile("rb").readline())
            self.assertEqual(response["error"], "dispatch_not_configured")
            self.assertNotIn("dispatch_effort", json.dumps(response))
            self.assertFalse(log.exists())
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
            temporary.cleanup()


if __name__ == "__main__":
    unittest.main()
