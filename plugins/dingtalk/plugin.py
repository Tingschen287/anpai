import argparse
import json
import os
from pathlib import Path
import selectors
import sys

from mapping import map_message
from upstream import OfflineUpstream, RealUpstream

MAX_LINE = 1024 * 1024


class DeliveryError(Exception):
    pass


def send(packet):
    raw = json.dumps(packet, ensure_ascii=False, allow_nan=False).encode("utf-8") + b"\n"
    if len(raw) - 1 > MAX_LINE:
        raise DeliveryError("outbound message too large")
    sys.stdout.buffer.write(raw)
    sys.stdout.buffer.flush()


def load_cursor(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return 0
    except (OSError, json.JSONDecodeError):
        raise ValueError("invalid cursor") from None
    if not isinstance(value, dict) or value.get("version") != 1:
        raise ValueError("invalid cursor")
    offset = value.get("offset")
    if type(offset) is not int or offset < 0:
        raise ValueError("invalid cursor")
    return offset


def save_cursor(path, offset):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump({"version": 1, "offset": offset}, stream, separators=(",", ":"))
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


class Plugin:
    def __init__(self, upstream, cursor_path, stdin_offset=0):
        self.upstream = upstream
        self.cursor_path = cursor_path
        self.cursor_offset = upstream.offset
        self.stdin_offset = stdin_offset
        self.initialized = False
        self.stopped = False
        self.pending = None
        self.next_id = 10000
        self.host_ids = set()

    def run(self):
        selector = selectors.DefaultSelector()
        selector.register(sys.stdin.fileno(), selectors.EVENT_READ)
        buffered = b""
        while not self.stopped:
            if self.initialized and self.pending is None:
                item = self.upstream.read()
                if item is not None:
                    self.emit(*item)
            for key, _ in selector.select(timeout=0.05):
                chunk = os.read(key.fd, 65536)
                if not chunk:
                    if self.stopped:
                        return
                    raise DeliveryError("host disconnected")
                buffered += chunk
                while b"\n" in buffered:
                    raw, buffered = buffered.split(b"\n", 1)
                    if len(raw) > MAX_LINE:
                        raise DeliveryError("invalid host input")
                    self.handle_line(raw + b"\n")
                    if self.stopped:
                        return
                if len(buffered) > MAX_LINE:
                    raise DeliveryError("invalid host input")

    def handle_line(self, line):
        try:
            packet = json.loads(line.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError):
            send({"jsonrpc": "2.0", "id": None,
                  "error": {"code": -32700, "message": "parse error"}})
            return
        if not isinstance(packet, dict):
            raise DeliveryError("invalid host input")
        if "method" not in packet:
            self.handle_response(packet)
            return
        method = packet.get("method")
        request_id = packet.get("id")
        if type(request_id) is not int or request_id < 1 or request_id in self.host_ids:
            raise DeliveryError("invalid host request")
        self.host_ids.add(request_id)
        if method == "initialize":
            params = packet.get("params")
            if self.initialized:
                self.error(request_id, -32001, "already initialized")
            elif not isinstance(params, dict) or params.get("protocol_version") != 1:
                self.error(request_id, -32602, "invalid initialize params")
            else:
                self.initialized = True
                send({"jsonrpc": "2.0", "id": request_id,
                      "result": {"protocol_version": 1, "capabilities": ["events"]}})
        elif not self.initialized:
            self.error(request_id, -32001, "not initialized")
        elif method == "shutdown":
            send({"jsonrpc": "2.0", "id": request_id, "result": {"accepted": True}})
            self.stopped = True
        else:
            self.error(request_id, -32601, "unknown method")

    def handle_response(self, packet):
        if self.pending is None or packet.get("id") != self.pending[0]:
            raise DeliveryError("unexpected host response")
        if "error" in packet or not isinstance(packet.get("result"), dict) \
                or packet["result"].get("accepted") is not True:
            raise DeliveryError("event was not persisted")
        save_cursor(self.cursor_path, self.pending[1])
        self.cursor_offset = self.pending[1]
        self.upstream.offset = self.pending[1]
        self.pending = None

    def emit(self, record, offset):
        params = map_message(record)
        request_id = self.next_id
        self.next_id += 1
        send({"jsonrpc": "2.0", "id": request_id, "method": "event.emit", "params": params})
        self.pending = (request_id, offset)

    def handle_stdin_message(self, line):
        if not self.initialized or self.pending is not None:
            raise DeliveryError("synthetic input outside initialized delivery")
        try:
            record = json.loads(line.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError):
            raise ValueError("invalid synthetic input") from None
        self.stdin_offset += len(line)
        self.emit(record, self.stdin_offset)

    @staticmethod
    def error(request_id, code, message):
        send({"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}})


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--adapter", choices=("offline", "real"), default="offline")
    parser.add_argument("--input", default="synthetic.ndjson")
    parser.add_argument("--data-dir", default="data")
    args = parser.parse_args(argv)
    if args.adapter == "real":
        try:
            RealUpstream()
        except (OSError, ValueError, RuntimeError) as exc:
            sys.stderr.write("dingtalk: " + str(exc) + "\n")
        return 2

    cursor_path = Path(args.data_dir) / "cursor.json"
    offset = load_cursor(cursor_path)
    upstream = OfflineUpstream(args.input, offset)
    plugin = Plugin(upstream, cursor_path, offset)
    try:
        if args.input == "-":
            original_handle_line = plugin.handle_line
            def handle_line(line):
                try:
                    packet = json.loads(line.decode("utf-8"))
                except (UnicodeError, json.JSONDecodeError):
                    packet = None
                if isinstance(packet, dict) and ("method" in packet or "id" in packet):
                    original_handle_line(line)
                else:
                    plugin.handle_stdin_message(line)
            plugin.handle_line = handle_line
        plugin.run()
        return 0
    except (DeliveryError, OSError, ValueError, BrokenPipeError):
        sys.stderr.write("dingtalk: offline delivery stopped\n")
        return 1
    finally:
        upstream.close()


if __name__ == "__main__":
    raise SystemExit(main())
