"""Synthetic NDJSON CLI. No model, authentication or user configuration access."""
import json
import os
from pathlib import Path
import signal
import sys
import time


def emit(value, split=False):
    data = (json.dumps(value, ensure_ascii=False) + "\n").encode()
    if split:
        for byte in data:
            os.write(1, bytes([byte]))
    else:
        os.write(1, data)


args = sys.argv[1:]
if args == ["--version"]:
    print("2.1.337 (Claude Code)")
    sys.exit(0)
if args == ["--help"]:
    # The service proves the supervisor launch against this listing, as it does with a real CLI.
    sys.stdout.write(Path(__file__).with_name("fake_help.txt").read_text(encoding="utf-8"))
    sys.exit(0)
message = json.loads(sys.stdin.readline())  # --input-format stream-json: one user message
assert "--input-format" in args and message["type"] == "user" and message["message"]["role"] == "user"
content = message["message"]["content"]
if content.startswith("岗位说明 · Bot v"):
    content = content.split("\n\n", 1)[1]
request = json.loads(content)
mode = request.get("mode", "basic")
flag = next((f for f in ("--resume", "--session-id") if f in args), None)
native = args[args.index(flag) + 1] if flag else "synthetic-native"
with open("fake-calls.jsonl", "a", encoding="utf-8") as log:
    log.write(json.dumps(dict(args=args, session=os.environ.get("ANPAI_SESSION"),
                              env={k: v for k, v in os.environ.items() if k.startswith("ANPAI_") or k == "PATH"})) + "\n")


def text(value):
    emit(dict(type="stream_event", event=dict(type="content_block_delta", index=0,
                                              delta=dict(type="text_delta", text=value))), True)


def result(error=False, input_tokens=7, output_tokens=3):
    emit(dict(type="result", session_id=native, is_error=error,
              subtype="error_during_execution" if error else "success",
              usage=dict(input_tokens=input_tokens, output_tokens=output_tokens),
              modelUsage={"haiku": {"inputTokens": 999999}},
              permission_denials=[{"tool_name": "Bash"}]))


def cancel(signum, frame):
    if mode == "two_stage_orphan_after_interrupt":
        child = os.fork()
        if child == 0:
            os.setpgid(0, 0)
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            null = os.open(os.devnull, os.O_WRONLY)
            os.dup2(null, 1)
            os.dup2(null, 2)
            Path("late-orphan").write_text(str(os.getpid()))
            time.sleep(30)
            os._exit(0)
        deadline = time.monotonic() + 2
        while not Path("late-orphan").exists() and time.monotonic() < deadline:
            time.sleep(.01)
        sys.exit(0)
    if mode == "two_stage_escape_after_interrupt":
        deadline = time.monotonic() + 2
        while not Path("child-escaped").exists() and time.monotonic() < deadline:
            time.sleep(.01)
        sys.exit(0)
    if mode in ("two_stage_exit_on_interrupt", "two_stage_child_holds_group", "two_stage_detached_child",
                 "two_stage_separate_group", "two_stage_complex_group", "two_stage_ignores_term",
                 "two_stage_session_orphan", "two_stage_orphan_before_interrupt", "two_stage_foreground_daemon"):
        sys.exit(0)  # Real Claude: no further result after the interrupt.
    if mode.startswith("two_stage") and mode != "two_stage_no_receipt":
        text("收到打断，后台任务已停止。")
        result(True, 11, 5)
        sys.exit(0)
    text("回执前🙂")
    if mode == "cancel_success":
        result()
    elif mode not in ("no_receipt", "two_stage_no_receipt"):
        result(True)
        text("回执后")
        result()  # Cannot promote an interrupted turn back to success.
    if mode in ("cancel_success", "no_receipt", "two_stage_no_receipt"):
        while True:  # No confirmed stop: timeout must still be unknown.
            time.sleep(.05)
    sys.exit(0)


signal.signal(signal.SIGINT, cancel)
emit(dict(type="system", subtype="init", session_id=native))
if mode == "try_supervisor_tool":
    # Apply the built-in allowlist, then run the actual MCP adapter for an allowed anpai tool.
    from string import Template
    import subprocess

    tool = request["tool"]
    builtins = args[args.index("--tools") + 1].split(",")
    allowed = args[args.index("--allowedTools") + 1].split(",")
    errors = [tool not in builtins and tool not in allowed]
    if tool in allowed:
        server = json.loads(args[args.index("--mcp-config") + 1])["mcpServers"]["anpai"]
        env = {key: Template(value).substitute(os.environ) for key, value in server["env"].items()}
        rpc = [
            {"method": "initialize", "id": 0},
            {"method": "tools/list", "id": 1},
            {"method": "tools/call", "id": 2, "params": {"name": tool.removeprefix("mcp__anpai__")}},
            {"method": "tools/call", "id": 3, "params": {"name": tool.removeprefix("mcp__anpai__")}},
            {"method": "tools/call", "id": 4, "params": {"name": "wait"}},
        ]
        reply = subprocess.run([server["command"], *server["args"]],
                               input="".join(json.dumps({"jsonrpc": "2.0", **call}) + "\n" for call in rpc),
                               text=True, capture_output=True, env=env, timeout=5, check=True)
        init, listed, first, second, refusal = map(json.loads, reply.stdout.splitlines())
        assert init["result"]["capabilities"] == {"tools": {}}
        assert {"mcp__anpai__" + tool["name"] for tool in listed["result"]["tools"]} == set(allowed)
        assert refusal["result"]["isError"]
        assert json.loads(refusal["result"]["content"][0]["text"])["error"]["code"] == "FORBIDDEN"
        errors = [first["result"]["isError"], second["result"]["isError"]]
    for index, error in enumerate(errors):
        emit(dict(type="user", message=dict(content=[dict(type="tool_result", tool_use_id=f"probe-{index}",
            content="synthetic tool permission", is_error=error)])))
    result()
    sys.exit(0)
if mode == "die":
    os.kill(os.getpid(), signal.SIGKILL)
if mode == "invalid":
    os.write(1, b"{broken}\n")
    sys.exit(0)
if mode == "oversize":
    os.write(1, b"x" * (1024 * 1024 + 1))
    sys.exit(0)
if mode == "stderr":
    os.write(2, b"synthetic-private-diagnostic" * 10000)
if mode == "mismatch":
    emit(dict(type="system", session_id="different-native"))
    sys.exit(0)
if mode == "missing_result":
    emit(dict(type="stream_event", event=dict(type="message_stop")))
    sys.exit(0)
if mode == "two_stage_orphan_before_interrupt":
    child = os.fork()
    if child == 0:
        os.setsid()
        if os.fork():
            os._exit(0)
        null = os.open(os.devnull, os.O_WRONLY)
        os.dup2(null, 1)
        os.dup2(null, 2)
        Path("early-orphan").write_text(str(os.getpid()))
        while True:
            with open("early-orphan-writes", "a", encoding="utf-8") as output:
                output.write("writing\n")
            time.sleep(.05)
    os.waitpid(child, 0)
    while not Path("early-orphan").exists():
        time.sleep(.01)
    # A second, observable child must still be collected when the daemon escapes.
    import subprocess
    subprocess.Popen([sys.executable, "-c",
        "import os,signal,time; from pathlib import Path; "
        "signal.signal(signal.SIGINT, signal.SIG_IGN); "
        "Path('known-child').write_text(str(os.getpid())); time.sleep(30)"],
        process_group=0, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    while not Path("known-child").exists():
        time.sleep(.01)
if mode == "two_stage_foreground_daemon":
    # Keep the intermediate parent alive long enough for periodic sampling,
    # then orphan a writer in its own session before emitting the first result.
    child = os.fork()
    if child == 0:
        os.setsid()
        if os.fork():
            time.sleep(2.5)
            os._exit(0)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        null = os.open(os.devnull, os.O_WRONLY)
        os.dup2(null, 1)
        os.dup2(null, 2)
        Path("foreground-daemon").write_text(str(os.getpid()))
        while True:
            with open("daemon-writes", "a", encoding="utf-8") as output:
                output.write("writing\n")
            time.sleep(.05)
    os.waitpid(child, 0)
    while not Path("foreground-daemon").exists():
        time.sleep(.01)
if mode == "two_stage_session_orphan":
    child = os.fork()
    if child == 0:
        if os.fork():
            os._exit(0)
        os.setpgid(0, 0)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        null = os.open(os.devnull, os.O_WRONLY)
        os.dup2(null, 1)
        os.dup2(null, 2)
        Path("session-orphan").write_text(str(os.getpid()))
        time.sleep(30)
        os._exit(0)
    os.waitpid(child, 0)
    while not Path("session-orphan").exists():
        time.sleep(.01)
if mode == "two_stage_escape_after_interrupt":
    import subprocess
    child_code = """import os, signal, time
from pathlib import Path
def escape(signum, frame):
    os.setsid()
    Path('child-escaped').touch()
signal.signal(signal.SIGINT, escape)
Path('escaping-child').write_text(str(os.getpid()))
while True:
    time.sleep(.05)
"""
    subprocess.Popen([sys.executable, "-c", child_code], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    while not Path("escaping-child").exists():
        time.sleep(.01)
if mode == "two_stage_detached_child":
    import subprocess
    subprocess.Popen([sys.executable, "-c",
        "import os,signal,time; from pathlib import Path; "
        "signal.signal(signal.SIGINT, signal.SIG_IGN); Path(\"detached-child\").write_text(str(os.getpid())); time.sleep(30)"],
        start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    while not Path("detached-child").exists():
        time.sleep(.01)
if mode in ("two_stage_separate_group", "two_stage_complex_group"):
    import subprocess
    child = subprocess.Popen(["/bin/sleep", str(request.get("duration", 30))], process_group=0,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    Path("separate-group-child").write_text(str(child.pid))
if mode == "two_stage_same_group":
    import subprocess
    child = subprocess.Popen(["/bin/sleep", str(request.get("duration", 30))],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    Path("same-group-child").write_text(str(child.pid))
if mode == "two_stage_same_group_held_pipe":
    import subprocess
    child = subprocess.Popen(["/bin/sleep", str(request.get("duration", 30))])
    Path("same-group-pipe-child").write_text(str(child.pid))
if mode == "two_stage_ignores_term":
    import subprocess
    subprocess.Popen([sys.executable, "-c",
        "import os,signal,time; from pathlib import Path; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "Path('ignored-term-child').write_text(str(os.getpid())); time.sleep(30)"],
        process_group=0, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    while not Path("ignored-term-child").exists():
        time.sleep(.01)
if mode == "two_stage_child_holds_group":
    import subprocess
    subprocess.Popen([sys.executable, "-c",
        "import signal,time; from pathlib import Path; "
        "import os; signal.signal(signal.SIGINT, signal.SIG_IGN); Path(\"child-ready\").write_text(str(os.getpid())); time.sleep(30)"])
    while not Path("child-ready").exists():
        time.sleep(.01)
if mode.startswith("two_stage"):
    # A CLI may finish an assistant response while a background task keeps the
    # same process alive and later causes a second response.
    emit(dict(type="assistant", message=dict(content=[dict(type="tool_use", id="background-1", name="Bash",
        input=dict(command=("python3 daemon.py" if mode in ("two_stage_orphan_before_interrupt", "two_stage_foreground_daemon") else
                            "sleep 30; echo done" if mode == "two_stage_complex_group" else "sleep 30"),
                   run_in_background=mode not in ("two_stage_foreground_daemon", "two_stage_orphan_before_interrupt")))])))
    emit(dict(type="user", message=dict(content=[dict(type="tool_result", tool_use_id="background-1",
        content="Command running in background with ID: fake-background")])))
    text("后台任务已开始。")
    result()
    Path("two-stage-ready").touch()
    while not Path("continue-two-stage").exists():
        time.sleep(.01)
    if mode == "two_stage_kill":
        os.kill(os.getpid(), signal.SIGKILL)
    if mode == "two_stage_exit1":
        sys.exit(1)
    text("中文，后台任务结束。")
    result(mode == "two_stage_final_error", 11, 5)
    sys.exit(0)
text("就绪")
if mode in ("cancel", "cancel_success", "no_receipt", "stall"):
    while True:
        time.sleep(.05)
path = Path("fake-context.json")
if request.get("remember"):
    path.write_text(json.dumps(request["remember"]), encoding="utf-8")
answer = json.loads(path.read_text()) if request.get("recall") else "中文\n第二行🙂"
emit(dict(type="stream_event", event=dict(type="message_start")))
if mode == "snapshot":
    emit(dict(type="assistant", message=dict(content=[dict(type="text", text=answer)])))
elif mode == "blocks":  # real Claude Code: thinking is stream block 0, one snapshot per block
    emit(dict(type="assistant", message=dict(content=[dict(type="thinking", thinking="")])))
    emit(dict(type="stream_event", event=dict(type="content_block_delta", index=1,
                                              delta=dict(type="text_delta", text=answer))))
    emit(dict(type="assistant", message=dict(content=[dict(type="text", text=answer)])))
else:
    text(answer)
    emit(dict(type="assistant", message=dict(content=[dict(type="text", text=answer),
        dict(type="tool_use", id="tool-1", name="Bash", input={"command": "synthetic"})])))
emit(dict(type="user", message=dict(content=[dict(type="tool_result", tool_use_id="tool-1",
                                                  content="<script>数据</script>", is_error=True)])))
result(mode in ("error", "two_stage_final_error"))
