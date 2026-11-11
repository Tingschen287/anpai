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
message = json.loads(sys.stdin.readline())  # --input-format stream-json: one user message
assert "--input-format" in args and message["type"] == "user" and message["message"]["role"] == "user"
request = json.loads(message["message"]["content"])
mode = request.get("mode", "basic")
flag = next((f for f in ("--resume", "--session-id") if f in args), None)
native = args[args.index(flag) + 1] if flag else "synthetic-native"
with open("fake-calls.jsonl", "a", encoding="utf-8") as log:
    log.write(json.dumps(dict(args=args, session=os.environ.get("ANPAI_SESSION"),
                              env={k: v for k, v in os.environ.items() if k.startswith("ANPAI_") or k == "PATH"})) + "\n")


def text(value):
    emit(dict(type="stream_event", event=dict(type="content_block_delta", index=0,
                                              delta=dict(type="text_delta", text=value))), True)


def result(error=False):
    emit(dict(type="result", session_id=native, is_error=error,
              subtype="error_during_execution" if error else "success",
              usage=dict(input_tokens=7, output_tokens=3),
              modelUsage={"haiku": {"inputTokens": 999999}},
              permission_denials=[{"tool_name": "Bash"}]))


def cancel(signum, frame):
    text("回执前🙂")
    if mode == "cancel_success":
        result()
    elif mode not in ("no_receipt", "two_stage_no_receipt"):
        result(True)
        text("回执后")
        result()  # Cannot promote an interrupted turn back to success.
    sys.exit(0)


signal.signal(signal.SIGINT, cancel)
emit(dict(type="system", subtype="init", session_id=native))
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
text("就绪")
if mode in ("two_stage", "two_stage_no_receipt", "two_stage_final_error"):
    # A CLI may finish an assistant response while a background task keeps the
    # same process alive and later causes a second response.
    result()
    Path("two-stage-ready").touch()
    while not Path("continue-two-stage").exists():
        time.sleep(.01)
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
