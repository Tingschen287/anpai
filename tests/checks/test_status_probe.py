import importlib.util
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PROBE = ROOT / "scripts" / "checks" / "status_probe.py"

FAKE = textwrap.dedent("""\
    import argparse, json, os, sys, threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from pathlib import Path

    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()
    if os.environ.get("ANPAI_ARGS_FILE"):
        Path(os.environ["ANPAI_ARGS_FILE"]).write_text(" ".join(sys.argv), encoding="utf-8")
    run = args.data_dir / "run"
    run.mkdir(parents=True)
    token = "probe-token"
    (run / "token").write_text(token + "\\n", encoding="utf-8")
    os.chmod(run / "token", 0o600)
    if os.environ.get("ANPAI_PID_FILE"):
        Path(os.environ["ANPAI_PID_FILE"]).write_text(str(os.getpid()), encoding="utf-8")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            host = self.headers.get("Host", "")
            if self.path.split("?")[0] != "/v1/status" or not host.startswith("127.0.0.1:"):
                self.send_error(404)
                return
            if self.headers.get("Authorization") != "Bearer " + token:
                self.send_error(401)
                return
            body = b'{"service":"probe"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    host, port = server.server_address
    print(json.dumps({"host": host, "port": port}), flush=True)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        worker.join()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()
""")


def load_probe():
    spec = importlib.util.spec_from_file_location("anpai_status_probe", PROBE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class StatusProbeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.probe = load_probe()

    def test_skip_when_core_api_is_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, out, err = self.run_probe(Path(tmp))
        self.assertEqual(code, 0, err)
        self.assertIn("SKIP core/api:", out)
        self.assertIn("不打 /v1/status", out)

    def test_serves_status_then_stops(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.write_fake(root, FAKE)
            pid_file = root / "pid"
            args_file = root / "args"
            os.environ["ANPAI_PID_FILE"] = str(pid_file)
            os.environ["ANPAI_ARGS_FILE"] = str(args_file)
            try:
                code, out, err = self.run_probe(root, timeout=5)
            finally:
                os.environ.pop("ANPAI_PID_FILE", None)
                os.environ.pop("ANPAI_ARGS_FILE", None)
            self.assertEqual(code, 0, err)
            self.assertIn("GET /v1/status 200", out)
            argv = args_file.read_text(encoding="utf-8")
            self.assertIn("--data-dir", argv)
            self.assertNotIn(str(Path.home() / ".anpai"), argv)
            pid = int(pid_file.read_text(encoding="utf-8"))
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

    def test_hang_is_nonzero(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.write_fake(root, "import time\ntime.sleep(30)\n")
            code, _out, err = self.run_probe(root, timeout=0.6)
        self.assertEqual(code, 1)
        self.assertIn("没有报出监听地址", err)

    def test_http_error_is_nonzero(self):
        broken = FAKE.replace('body = b\'{"service":"probe"}\'', "body = b'not-json'", 1)
        broken = broken.replace("self.send_response(200)", "self.send_response(500)", 1)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.write_fake(root, broken)
            code, _out, err = self.run_probe(root, timeout=5)
        self.assertEqual(code, 1, err)
        self.assertIn("返回 500", err)

    def test_smoke_shell_syntax(self):
        checks = ROOT / "scripts" / "checks"
        for name in ("smoke.sh", "local-ci.sh"):
            subprocess.run(["bash", "-n", str(checks / name)], check=True)

        smoke = (checks / "smoke.sh").read_text(encoding="utf-8")
        self.assertNotIn("${CI:-}", smoke)
        self.assertIn("swift build --disable-automatic-resolution", smoke)
        self.assertIn("env -u ANPAI_WINDOW_TESTS", smoke)
        self.assertIn("--filter ", smoke)

    def test_local_ci_rejects_missing_sha_without_github_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            scratch = Path(tmp)
            marker = scratch / "gh-called"
            gh = scratch / "gh"
            gh.write_text('#!/bin/sh\n: > "$GH_CALL_MARKER"\n', encoding="utf-8")
            gh.chmod(0o700)
            sha = "f" * 40
            result = subprocess.run(
                ["bash", str(ROOT / "scripts" / "checks" / "local-ci.sh"), sha],
                env={**os.environ, "PATH": f"{tmp}{os.pathsep}{os.environ['PATH']}",
                     "GH_CALL_MARKER": str(marker)},
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("unknown commit", result.stderr)
            self.assertFalse(marker.exists())

    def run_probe(self, root: Path, timeout: float = 5):
        from contextlib import redirect_stderr, redirect_stdout
        from io import StringIO
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = self.probe.probe(root, timeout=timeout)
        return code, out.getvalue(), err.getvalue()

    def write_fake(self, root: Path, source: str):
        path = root / "core" / "api" / "__main__.py"
        path.parent.mkdir(parents=True)
        path.write_text(source, encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
