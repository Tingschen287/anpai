import importlib.util
import os
import shlex
import shutil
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
    parser.add_argument("--workspace")
    parser.add_argument("--test-config")
    parser.add_argument("--claude-command")
    args = parser.parse_args()
    if os.environ.get("PROBE_ARGS_FILE"):
        Path(os.environ["PROBE_ARGS_FILE"]).write_text(" ".join(sys.argv), encoding="utf-8")
    run = args.data_dir / "run"
    run.mkdir(parents=True)
    token = "probe-token"
    (run / "token").write_text(token + "\\n", encoding="utf-8")
    os.chmod(run / "token", 0o600)
    if os.environ.get("PROBE_PID_FILE"):
        Path(os.environ["PROBE_PID_FILE"]).write_text(str(os.getpid()), encoding="utf-8")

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
            os.environ["PROBE_PID_FILE"] = str(pid_file)
            os.environ["PROBE_ARGS_FILE"] = str(args_file)
            try:
                code, out, err = self.run_probe(root, timeout=5)
            finally:
                os.environ.pop("PROBE_PID_FILE", None)
                os.environ.pop("PROBE_ARGS_FILE", None)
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

    def test_smoke_keeps_inherited_live_checks_and_native_clis_disabled(self):
        self.check_smoke()

    def test_smoke_rejects_cli_bypass_in_every_test_phase(self):
        for phase in ("contract", "unit", "status", "swift"):
            with self.subTest(phase=phase):
                self.check_smoke(bypass=phase)

    def check_smoke(self, *, bypass=None):
        with tempfile.TemporaryDirectory(prefix="anpai-smoke-test-") as tmp:
            scratch = Path(tmp)
            checks = scratch / "scripts" / "checks"
            checks.mkdir(parents=True)
            shutil.copyfile(ROOT / "scripts" / "checks" / "smoke.sh", checks / "smoke.sh")
            mac = scratch / "mac" / "scripts"
            mac.mkdir(parents=True)
            (mac / "check-liang.sh").touch()
            bin_dir = scratch / "bin"
            bin_dir.mkdir()
            invoked = scratch / "native-invoked"

            def executable(path, script):
                path.write_text(script, encoding="utf-8")
                path.chmod(0o700)

            for cli in ("claude", "codex", "grok", "kimi"):
                executable(bin_dir / cli, f"#!/bin/sh\nprintf '%s\\n' {cli} >> {shlex.quote(str(invoked))}\n"
                           "echo 'fixture 1.0'\n")
            swift = ("#!/bin/sh\nif [ \"$1\" = test ]; then codex --version; else exit 0; fi\nexit 73\n"
                     if bypass == "swift" else "#!/bin/sh\nexit 73\n")
            executable(bin_dir / "swift", swift)
            python = scratch / ".venv-dev" / "bin" / "python"
            python.parent.mkdir(parents=True)
            inherited = scratch / "inherited-flags"
            flags = ("ANPAI_REAL_CLAUDE", "ANPAI_REAL_CODEX", "ANPAI_REAL_KIMI", "ANPAI_REAL_GROK",
                     "ANPAI_REAL_FUTURE", "ANPAI_M1_REAL_CLAUDE", "ANPAI_M2_REAL_ACP",
                     "ANPAI_PACKAGE_TEST_APP", "ANPAI_RUNTIME_DIR")
            executable(python, f"#!{sys.executable}\n" + textwrap.dedent(f"""\
                import os, subprocess, sys
                from pathlib import Path
                args = sys.argv[1:]
                if args[:2] == ['-m', 'unittest']:
                    phase = 'unit' if args[2] == 'discover' else 'contract'
                    if phase == {bypass!r}:
                        subprocess.run(['codex', '--version'])
                    Path({str(inherited)!r}).write_text(','.join(key for key in {flags!r} if key in os.environ))
                    print('Ran 1 test')
                elif Path(args[0]).name == 'test_groups.py':
                    print('tests')
                elif Path(args[0]).name == 'status_probe.py':
                    if {bypass!r} == 'status':
                        subprocess.run(['codex', '--version'])
                    os.execv(sys.executable, [sys.executable, {str(PROBE)!r}, '--root', {str(ROOT)!r}])
                """))
            result = subprocess.run(
                ["bash", str(checks / "smoke.sh")],
                env={**os.environ, **dict.fromkeys(flags, "1"), "HOME": tmp, "TMPDIR": "/tmp",
                     "ANPAI_RUNTIME_DIR": str(scratch / "inherited-run"),
                     "ANPAI_LIANG_PATH": tmp, "PATH": f"{bin_dir}{os.pathsep}{os.defpath}"},
                capture_output=True, text=True, timeout=20,
            )
            if bypass:
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("smoke: CLI bypass: codex", result.stderr)
            else:
                self.assertEqual(result.returncode, 73, result.stdout + result.stderr)
                self.assertIn("GET /v1/status 200", result.stdout)
            with self.subTest(boundary="inherited flags"):
                self.assertEqual(inherited.read_text(), "")
            with self.subTest(boundary="native probes"):
                self.assertFalse(invoked.exists())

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
