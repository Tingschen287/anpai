"""Private stdio fault injector. Normal payloads come from the shipped Graph."""
import asyncio
import json
import os
from pathlib import Path
import runpy
import sys


FIRST_PROBE = 1_000_000


def audit_graph(root, controller):
    diagnostic = root / "writes.jsonl"
    isolated = root.parent
    data = isolated / "data"
    workspace = isolated / "workspace"

    def audit(event, args):
        category = None
        if event == "sqlite3.connect":
            category = "sqlite"
        if event == "subprocess.Popen":
            argv = args[1]
            expected = argv[:3] == [sys.executable, "-I", "-B"] and argv[3] == controller
            if not (expected and len(argv) >= 9 and argv[8] in
                    {"next", "read-project", "read-node-directory", "read-events"}):
                category = "control"
        paths = ()
        if event == "open" and args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC):
            paths = args[:1]
        elif event in {"os.remove", "os.mkdir", "os.rmdir", "os.chmod", "os.link", "os.symlink", "os.rename"}:
            paths = args[:2] if event in {"os.link", "os.symlink", "os.rename"} else args[:1]
        for value in paths:
            if not isinstance(value, (str, bytes, os.PathLike)):
                continue
            path = Path(os.fsdecode(value)).resolve()
            if path.is_relative_to(workspace):
                category = "graph" if path.name == "work-graph.yaml" else "control"
            elif path.parent == data and path.name.startswith("ledger.sqlite3"):
                category = "sqlite"
        if category:
            with diagnostic.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(category) + "\n")
            raise PermissionError("Graph peer attempted an out-of-scope write")

    sys.addaudithook(audit)


class Channel:
    def __init__(self, root, reader, *, trace=False):
        self.root, self.reader, self.trace = root, reader, trace
        self.last_probe = 0

    def send(self, packet):
        sys.stdout.buffer.write(json.dumps(packet).encode() + b"\n")
        sys.stdout.buffer.flush()
        if self.trace and packet.get("method") == "task.project" and packet["id"] < FIRST_PROBE:
            with (self.root / "source.jsonl").open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(packet["params"]) + "\n")

    async def readline(self):
        while line := await self.reader.readline():
            packet = json.loads(line)
            if "method" in packet or packet["id"] < FIRST_PROBE:
                return line
            path = self.root / f'reply-{packet["id"]}.json'
            path.write_text(json.dumps(packet), encoding="utf-8")
        return b""

    def _record_inject_failure(self, exc):
        payload = json.dumps(
            {"error": f"{type(exc).__name__}: {exc}", "probe": self.last_probe},
            ensure_ascii=False,
        )
        temporary = self.root / "inject-error.json.tmp"
        try:
            temporary.write_text(payload, encoding="utf-8")
            temporary.replace(self.root / "inject-error.json")
        except OSError:
            temporary.unlink(missing_ok=True)

    async def inject(self):
        try:
            while True:
                path = self.root / "send.json"
                if path.is_file():
                    packet = json.loads(path.read_bytes())
                    if packet["id"] != self.last_probe:
                        self.last_probe = packet["id"]
                        self.send(packet)
                await asyncio.sleep(.02)
        except Exception as exc:
            self._record_inject_failure(exc)
            raise

    async def foreign_peer(self):
        while line := await self.readline():
            packet = json.loads(line)
            method = packet.get("method")
            if method == "initialize":
                self.send({"jsonrpc": "2.0", "id": packet["id"],
                           "result": {"protocol_version": 1, "capabilities": ["projections"]}})
            if method == "shutdown":
                self.send({"jsonrpc": "2.0", "id": packet["id"], "result": {"accepted": True}})
                return


async def main(root, *graph_args):
    reader = asyncio.StreamReader(limit=1_048_577)
    transport, _ = await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer)
    channel = Channel(root, reader, trace=bool(graph_args))
    injection = asyncio.create_task(channel.inject())
    try:
        if graph_args:
            plugin, controller, workspace = graph_args
            audit_graph(root, controller)
            graph_class = runpy.run_path(plugin)["Graph"]
            graph = graph_class(controller, Path(workspace), sys.stdout.buffer)
            graph.send = lambda request_id, **fields: channel.send({"jsonrpc": "2.0", "id": request_id, **fields})
            await graph.serve(channel)
        else:
            await channel.foreign_peer()
    finally:
        injection.cancel()
        await asyncio.gather(injection, return_exceptions=True)
        transport.close()


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1]), *sys.argv[2:]))
