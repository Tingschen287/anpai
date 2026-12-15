"""Optional native wall time. Never publish raw timing events to the transcript."""
from contextlib import ExitStack
from datetime import datetime
import json
import os
import re
import stat
from uuid import UUID


_MAX_UNIX_SECONDS = 253402300799  # Last second of year 9999.


def _valid_number(value):
    from core.backend.sessions import MAX_DURATION_MS
    return type(value) is int and 0 <= value <= MAX_DURATION_MS


def _native(handle, duration):
    # The backend registry imports connector definitions during initialization.
    from core.backend.sessions import NativeTurnTiming
    return NativeTurnTiming(handle.session.id, handle.id, duration_ms=duration)


def claude_result(turn, raw):
    if turn.state != "running" or turn.cancel_at is not None:
        return
    duration = raw.get("duration_ms")
    identity = raw.get("uuid")
    # Only an identified retransmission can be distinguished from a second result.
    if turn.result_seen:
        if not identity or turn.result_key != (identity, duration, raw["is_error"]) or not _valid_number(duration):
            turn.native_timing = None
        return
    if _valid_number(duration):
        if isinstance(identity, str):
            turn.result_key = (identity, duration, raw["is_error"])
        turn.native_timing = _native(turn, duration)


class CodexTiming:
    """One exec process. Require both edges to identify the same native turn."""

    def __init__(self, home):
        self.home = home
        self.thread = self.turn = None
        self.complete = False

    def observe(self, raw):
        kind = raw["type"]
        if kind == "thread.started":
            if self.thread is not None or not raw.get("thread_id"):
                self.home = None
            self.thread = raw.get("thread_id")
        elif kind == "turn.started":
            ident = raw.get("turn_id")
            if not self.thread or self.turn is not None or not isinstance(ident, str) or not ident.strip():
                self.home = None
            self.turn = ident if self.home else None
        elif kind in ("turn.completed", "turn.failed"):
            if self.complete or not self.turn or self.turn != raw.get("turn_id"):
                self.home = None
            self.complete = True

    def resolve(self, handle):
        if not self.home or not self.complete or self.thread != handle.session.native_id:
            return None
        try:
            duration = self._read()
        except (OSError, ValueError, OverflowError, RecursionError):
            return None
        if _valid_number(duration):
            return _native(handle, duration)

    def _read(self):
        # A UUIDv7 thread names one creation day. Never search other days or homes.
        thread = UUID(self.thread)
        if thread.version != 7 or str(thread) != self.thread or not os.path.isabs(self.home):
            return None
        day = datetime.fromtimestamp((thread.int >> 80) / 1000)
        directory = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        with ExitStack() as stack:
            parent = None
            for part in (self.home, "sessions", *day.strftime("%Y/%m/%d").split("/")):
                parent = os.open(part, directory, dir_fd=parent)
                stack.callback(os.close, parent)
            pattern = re.compile(r"rollout-" + day.strftime("%Y-%m-%d") +
                                 r"T\d\d-\d\d-\d\d-" + str(thread) + r"\.jsonl")
            names = [name for name in os.listdir(parent) if pattern.fullmatch(name)]
            if len(names) != 1:
                return None
            fd = os.open(names[0], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 32 << 20:
                    return None
                duration = _task_duration(stream, self.turn)
                if os.fstat(fd).st_mtime_ns == info.st_mtime_ns:
                    return duration


# Match the verified rollout envelope before decoding. Skip response items,
# messages and tool output, including any embedded JSON that looks like a task.
_ROW = re.compile(rb'^\s*\{\s*(?:"timestamp"\s*:\s*"[^"]*"\s*,\s*)?"type"\s*:\s*"([a-z_]+)"'
                  rb'\s*,\s*"payload"\s*:\s*\{\s*')
_KIND = re.compile(rb'"type"\s*:\s*"([a-z_]+)"')
_LAST_MESSAGE = re.compile(rb'"last_agent_message"\s*:\s*"(?:[^"\\]++|\\.)*"')


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("ambiguous timing metadata")
    return fields


def _task_duration(stream, turn_id):
    start = duration = None
    for line in stream:
        row = _ROW.match(line)
        if not row or not line.rstrip().endswith(b"}"):
            return None
        if row[1] != b"event_msg":
            continue
        kind = _KIND.match(line, row.end())
        if not kind:
            return None
        if kind[1] not in (b"task_started", b"task_complete"):
            continue
        # A task_complete may also carry the final assistant message. Remove
        # that string before JSON decoding, never return or log it.
        event = json.loads(_LAST_MESSAGE.sub(b'"last_agent_message":null', line),
                           object_pairs_hook=_unique_fields)
        task = event.get("payload")
        if event.get("type") != "event_msg" or not isinstance(task, dict):
            return None
        if not isinstance(task.get("turn_id"), str) or not task["turn_id"].strip():
            return None
        if task["turn_id"] != turn_id:
            continue
        if task.get("type") == "task_started":
            if start is not None:
                return None
            start = task.get("started_at")
            if not _valid_number(start) or start > _MAX_UNIX_SECONDS:
                return None
        elif task.get("type") == "task_complete":
            reported = task.get("started_at", start)
            if duration is not None or not _valid_number(reported) or reported != start:
                return None
            end = task.get("completed_at")
            if "completed_at" in task and (not _valid_number(end) or not start <= end <= _MAX_UNIX_SECONDS):
                return None
            if "duration_ms" in task:
                duration = task["duration_ms"]
            else:
                # 0.177.4 task timestamps are Unix seconds.
                if end is None:
                    return None
                duration = (end - start) * 1000
            if not _valid_number(duration):
                return None
        else:
            return None
    return duration
