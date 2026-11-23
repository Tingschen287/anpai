#!/usr/bin/env python3
"""有 core/api 时启动本机服务，打 GET /v1/status，再停掉。

通过 core/api 的测试模式注入 fake 连接器，使用临时数据目录和随机端口。

进程往 stdout 打一行 JSON ``{"host","port"}``（必须 flush），
令牌写在 ``<data-dir>/run/token``，内容是裸令牌。
只接受 127.0.0.1。没有 core/api 目录时打印 SKIP，退出码 0。
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path


def _stop(proc: subprocess.Popen) -> bool:
    if proc.poll() is not None:
        return True
    try:
        os.killpg(proc.pid, signal.SIGINT)
    except ProcessLookupError:
        return True
    try:
        proc.wait(timeout=3)
        return True
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        return True
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        return False
    return True


def _ready(proc: subprocess.Popen, deadline: float) -> dict | None:
    lines: queue.Queue[bytes | None] = queue.Queue()

    def read_stdout() -> None:
        assert proc.stdout is not None
        try:
            for raw in iter(proc.stdout.readline, b""):
                lines.put(raw)
        finally:
            lines.put(None)

    threading.Thread(target=read_stdout, daemon=True).start()
    while time.monotonic() < deadline:
        if proc.poll() is not None and lines.empty():
            return None
        try:
            raw = lines.get(timeout=0.05)
        except queue.Empty:
            continue
        if raw is None:
            return None
        text = raw.decode("utf-8", "replace").strip()
        if not text:
            continue
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and "host" in parsed and "port" in parsed:
            return parsed
    return None


def _token(path: Path, proc: subprocess.Popen, deadline: float) -> str:
    while time.monotonic() < deadline:
        if path.is_file():
            token = path.read_text(encoding="utf-8").strip()
            if token:
                return token
        if proc.poll() is not None:
            break
        time.sleep(0.05)
    return ""


def _status(port: int, token: str, timeout: float) -> tuple[int, bytes]:
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/v1/status",
        headers={"Authorization": f"Bearer {token}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read(65536)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(65536)


def _run(root: Path, python: str, timeout: float) -> int:
    env = {key: value for key, value in os.environ.items() if not key.startswith("ANPAI_")}
    env["ANPAI_TEST_MODE"] = "1"
    env["PYTHONPATH"] = str(root)
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    stderr_parts: list[bytes] = []
    proc: subprocess.Popen | None = None
    drain: threading.Thread | None = None
    code = 1
    with tempfile.TemporaryDirectory(prefix="anpai-smoke-") as tmp:
        scratch = Path(tmp)
        data_dir = scratch / "data"
        data_dir.mkdir()
        config = scratch / "test.json"
        config.write_text("{}", encoding="utf-8")
        try:
            proc = subprocess.Popen(
                [python, "-m", "core.api", "--data-dir", str(data_dir), "--port", "0",
                 "--workspace", str(scratch), "--test-config", str(config),
                 "--claude-command", shlex.quote(str(scratch / "disabled-claude"))],
                cwd=root,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )

            def read_err() -> None:
                assert proc is not None and proc.stderr is not None
                stderr_parts.append(proc.stderr.read())

            drain = threading.Thread(target=read_err, daemon=True)
            drain.start()
            deadline = time.monotonic() + timeout
            info = _ready(proc, deadline)
            if info is None:
                print("core/api 没有报出监听地址", file=sys.stderr)
            elif str(info["host"]) != "127.0.0.1":
                print(f"core/api 不在 127.0.0.1: {info['host']}", file=sys.stderr)
            else:
                port = int(info["port"])
                token = _token(data_dir / "run" / "token", proc, deadline) if 0 < port < 65536 else ""
                if not 0 < port < 65536:
                    print(f"core/api 端口无效: {info['port']}", file=sys.stderr)
                elif not token:
                    print("core/api 没有写入 data-dir/run/token", file=sys.stderr)
                else:
                    remaining = max(1.0, deadline - time.monotonic())
                    try:
                        status, body = _status(port, token, remaining)
                    except (urllib.error.URLError, TimeoutError, OSError) as exc:
                        print(f"GET /v1/status 失败: {exc}", file=sys.stderr)
                    else:
                        try:
                            payload = json.loads(body.decode("utf-8"))
                        except (UnicodeError, json.JSONDecodeError):
                            payload = None
                        if status != 200 or not isinstance(payload, dict):
                            print(f"GET /v1/status 返回 {status}", file=sys.stderr)
                        else:
                            print("GET /v1/status 200")
                            code = 0
        finally:
            stopped = proc is None or _stop(proc)
            if drain is not None:
                drain.join(timeout=2)
            if not stopped:
                print("core/api 没有停下来", file=sys.stderr)
                code = 1
            if code != 0 and stderr_parts:
                tail = b"".join(stderr_parts).decode("utf-8", "replace")[-2000:]
                if tail:
                    print(tail, file=sys.stderr, end="" if tail.endswith("\n") else "\n")
    return code


def probe(root: Path, *, python: str | None = None, timeout: float = 10.0) -> int:
    if not (root / "core" / "api").is_dir():
        print("SKIP core/api: 目录不存在，不打 /v1/status")
        return 0
    try:
        return _run(root, python or sys.executable, timeout)
    except Exception as exc:
        print(f"core/api 探针失败: {exc}", file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="有 core/api 时打 GET /v1/status，然后停服务。")
    parser.add_argument("--root", type=Path)
    parser.add_argument("--timeout", type=float, default=10.0)
    args = parser.parse_args(argv)
    root = (args.root or Path(__file__).resolve().parents[2]).resolve()
    if not root.is_dir():
        print(f"status: 目录不存在: {root}", file=sys.stderr)
        return 2
    return probe(root, timeout=args.timeout)


if __name__ == "__main__":
    sys.exit(main())
