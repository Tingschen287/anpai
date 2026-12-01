"""Read configured projects through projectctl and emit durable readiness events."""

import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from subprocess import CalledProcessError
import sys
from tempfile import NamedTemporaryFile
import time


SOURCE = "graph"
STATES = {
    "planned": "new", "ready": "new", "running": "running",
    "submitted": "waiting", "rework": "waiting", "blocked": "waiting", "failed": "waiting",
    "accepted": "done", "superseded": "dropped",
}
READ_ERRORS = (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError)
PROJECTION_READ_ERRORS = (CalledProcessError, *READ_ERRORS)
PROJECT_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
NODE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}")
MAX_LINE = 1024 * 1024
MAX_CONFIG = 64 * 1024
POLL_SECONDS = 5
READ_TIMEOUT = 10
ACK_TIMEOUT = 30
RETRY_SECONDS = 60
PANEL_LIMIT = 50


def configured_projects(workspace):
    try:
        fd = os.open("projects.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {}
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError("invalid Graph project configuration")
        raw = handle.read(MAX_CONFIG + 1)
    if len(raw) > MAX_CONFIG:
        raise ValueError("Graph project configuration is too large")
    projects = json.loads(raw)
    if not isinstance(projects, dict):
        raise ValueError("Graph project configuration must be an object")
    roots = {}
    for project, relative in projects.items():
        if not PROJECT_ID.fullmatch(project) or not isinstance(relative, str) or not relative:
            raise ValueError("invalid Graph project binding")
        path = Path(relative)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError("invalid Graph project path")
        root = workspace / path
        # Refuse aliases, including a symlink that points elsewhere inside the workspace.
        if root.resolve() != root:
            raise ValueError("invalid Graph project path")
        roots[project] = root
    if len(roots) != len(set(roots.values())):
        raise ValueError("multiple Graph IDs refer to one project")
    return roots


async def read_projectctl(controller, root, command, *args):
    python = [sys.executable, "-I", "-B"]
    vendor = Path(controller).parent / "vendor"
    if vendor.is_dir():
        # The signed bundle carries PyYAML next to its controller.
        # Ignore installed site packages and load only this bundled dependency.
        python.extend(("-S", "-c",
                       "import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); "
                       "runpy.run_path(sys.argv.pop(1), run_name='__main__')",
                       str(vendor)))
    process = await asyncio.create_subprocess_exec(
        *python, controller, "--project", str(root), "--format", "json", command, *args,
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(), READ_TIMEOUT)
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
    if process.returncode:
        raise CalledProcessError(process.returncode, command)
    response = json.loads(output)
    if response.get("ok") is not True:
        raise ValueError("invalid Graph controller response")
    result = response["result"]
    if command == "next":
        if not isinstance(result, list):
            raise ValueError("invalid projectctl next response")
    elif result["project_root"] != str(root):
        raise ValueError("invalid Graph controller project root")
    return result


async def project_summary(controller, project, root):
    # projectctl can resolve a missing project to an ancestor.
    graph = root / "work-graph.yaml"
    if graph.is_symlink() or not graph.is_file():
        raise ValueError("Graph project root has no regular work-graph.yaml")
    summary = await read_projectctl(controller, root, "read-project")
    if summary["project"]["id"] != project:
        raise ValueError("Graph project ID does not match configuration")
    return summary


def check_snapshot(summary, other):
    if any(other[field] != summary[field] for field in ("graph", "event_cursor")):
        raise ValueError("Graph changed during scan")


async def ready_nodes(controller, project, root, summary):
    # next opens the controller's lock for writing. Refuse redirected or special files.
    lock = root / "4.eval/control/.projectctl.lock"
    if lock.resolve() != lock or (lock.exists() and not lock.is_file()):
        raise ValueError("invalid Graph project lock path")
    nodes = await read_projectctl(controller, root, "next")
    check_snapshot(summary, await read_projectctl(controller, root, "read-project"))
    ready = [node["id"] for node in nodes]
    if not all(isinstance(node, str) and NODE_ID.fullmatch(node) for node in ready):
        raise ValueError("Graph controller returned an invalid node ID")
    return ready


def task_file(name):
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {}
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError("invalid Graph Task bindings")
        return json.load(handle)


async def node_projections(controller, project, root, node_ids):
    summary = await project_summary(controller, project, root)
    directory = await read_projectctl(controller, root, "read-node-directory")
    check_snapshot(summary, directory)
    nodes = {node["id"]: node for node in directory["nodes"]}
    targets = {nodes[name]["last_event"]["event_id"]: name for name in node_ids
               if name in nodes and nodes[name]["last_event"]}
    results = {name: None for name in node_ids if name in nodes}
    before = []
    while targets:
        page = await read_projectctl(controller, root, "read-events", "--limit", "500", *before)
        check_snapshot(summary, page)
        for event in page["events"]:
            name = targets.pop(event["event_id"], None)
            if name is not None:
                revision, status = event["seq"], nodes[name]["status"]
                if event["node_id"] != name or type(revision) is not int or revision < 1:
                    raise ValueError("invalid Graph source revision")
                results[name] = (revision, status, STATES[status])
        if targets and not page["page"]["has_more"]:
            raise ValueError("missing Graph node event")
        before = ["--before", page["page"]["before_cursor"]]
    return results


def ready_event(project, node):
    return {
        "source": SOURCE,
        "sender_id": SOURCE,
        "dedupe_key": f"node.ready:{project}:{node}",
        "raw_text": json.dumps(
            {"kind": "node.ready", "graph_ref": {"project": project, "node": node}},
            separators=(",", ":"),
        ),
    }


def publish_scan_status(started, projects, controller_errors, projections):
    with NamedTemporaryFile(mode="w", dir=".", encoding="utf-8", delete_on_close=False) as staged:
        json.dump({"pid": os.getpid(), "started_ns": started, "projects": projects,
                   "controller_errors": controller_errors, "projections": projections}, staged)
        staged.close()
        Path(staged.name).replace("scan-status.json")


class Graph:
    def __init__(self, controller, workspace, writer):
        self.controller = controller
        self.workspace = workspace
        self.writer = writer
        self.acked = set()
        self.projected = {}
        self.retry_after = 0
        self.sequence = 0
        self.pending = None
        self.published_panel = None

    def send(self, request_id, **fields):
        self.writer.write(json.dumps({"jsonrpc": "2.0", "id": request_id, **fields}).encode() + b"\n")
        self.writer.flush()

    async def request(self, method, params):
        self.sequence += 1
        receipt = asyncio.get_running_loop().create_future()
        self.pending = (self.sequence, receipt)
        try:
            self.send(self.sequence, method=method, params=params)
            return await asyncio.wait_for(receipt, ACK_TIMEOUT)
        finally:
            self.pending = None

    async def emit(self, event):
        if time.monotonic() < self.retry_after:
            return False
        if await self.request("event.emit", event) == {"accepted": True}:
            return True
        self.retry_after = time.monotonic() + RETRY_SECONDS
        return False

    async def publish_panel(self, projects, summaries):
        # The host rechecks authorization at commit; this handoff only avoids
        # sending callbacks when no panel grant is active.
        try:
            granted = task_file("panel-access.json").get("enabled") is True
        except READ_ERRORS:
            granted = False
        if not granted:
            self.published_panel = None
            return
        items = []
        for project in sorted(projects)[:PANEL_LIMIT]:
            if project in summaries:
                name = summaries[project]["project"].get("short_name") or project
                if isinstance(name, str):
                    items.append({"id": project, "label": name})
        panel = {"id": "directory", "title": "Graph", "slot": "right", "kind": "list",
                 "data": {"items": items}}
        # The Mac can select projects beyond this panel's display limit.
        revisions = {project: (summary.get("graph"), summary.get("event_cursor"))
                     for project, summary in summaries.items()}
        snapshot = (panel, revisions)
        if snapshot != self.published_panel and await self.request("panel.update", panel) == {"accepted": True}:
            self.published_panel = snapshot

    async def scan_projections(self, projects):
        statuses = {}
        grouped = {}
        try:
            bindings = task_file("task-bindings.json")
            receipts = task_file("task-receipts.json")
            for task_id, ref in bindings.items():
                grouped.setdefault(ref["project"], {})[task_id] = ref
        except READ_ERRORS:
            return {"@bindings": "unavailable"}
        self.projected = {task_id: row for task_id, row in self.projected.items() if task_id in bindings}
        for project, tasks in grouped.items():
            try:
                observed = await node_projections(
                    self.controller, project, projects[project], {ref["node"] for ref in tasks.values()})
            except PROJECTION_READ_ERRORS:
                statuses.update(dict.fromkeys(tasks, "unavailable"))
                for task_id in tasks:
                    self.projected.pop(task_id, None)
                continue
            for task_id, ref in tasks.items():
                if ref["node"] not in observed:
                    statuses[task_id] = "unavailable"
                    self.projected.pop(task_id, None)
                    continue
                observation = observed[ref["node"]]
                statuses[task_id] = "settled"
                # Nodes without a node-specific event have no positive revision.
                if observation is None:
                    continue
                rev, source_state, state = observation
                params = {"task_id": task_id, "source_ref": ref, "source_revision": rev,
                          "source_state": source_state, "state": state}
                # The host persists these observations and retries pending gates;
                # the exact match prevents stale receipts hiding newer states.
                if receipts.get(task_id) == params or self.projected.get(task_id) == params:
                    continue
                response = await self.request("task.project", params)
                if response == {"projection": "applied", "reason": None}:
                    self.projected[task_id] = params
                elif response != {"projection": "pending", "reason": "REVIEW_REQUIRED"}:
                    statuses[task_id] = "unavailable"
        return statuses

    async def scan(self):
        started = time.monotonic_ns()
        statuses = {}
        controller_errors = {}
        candidates = {}
        summaries = {}
        try:
            projects = configured_projects(self.workspace)
        except (OSError, RuntimeError, ValueError):
            projects = {}
            statuses["@configuration"] = "unavailable"
        for project, root in projects.items():
            try:
                summaries[project] = await project_summary(self.controller, project, root)
                candidates[project] = await ready_nodes(self.controller, project, root, summaries[project])
            except CalledProcessError as exc:
                controller_errors[project] = {"command": exc.cmd, "exit_code": exc.returncode}
                statuses[project] = "unavailable"
            except READ_ERRORS:
                statuses[project] = "unavailable"
        next_failed = any(error["command"] == "next" for error in controller_errors.values())
        for project, ready in candidates.items():
            statuses[project] = "settled"
            for node in ready:
                event = ready_event(project, node)
                key = event["dedupe_key"]
                if key in self.acked:
                    continue
                if next_failed or not await self.emit(event):
                    statuses[project] = "unconfirmed"
                    break
                self.acked.add(key)
        projections = await self.scan_projections(projects)
        await self.publish_panel(projects, summaries)
        # Keep the host ledger as the only persistent dedupe authority.
        # The scan status is a local diagnostic and never drives the scanner.
        try:
            publish_scan_status(started, statuses, controller_errors, projections)
        except OSError:
            pass

    async def poll(self):
        while True:
            await self.scan()
            await asyncio.sleep(POLL_SECONDS)

    async def serve(self, reader):
        # A production peer sends initialize and shutdown. All other messages
        # are receipts for previously issued requests.
        poll = None
        try:
            while True:
                read = asyncio.create_task(reader.readline())
                try:
                    if poll is not None:
                        await asyncio.wait((read, poll), return_when=asyncio.FIRST_COMPLETED)
                        if poll.done():
                            poll.result()
                    line = await read
                finally:
                    if not read.done():
                        read.cancel()
                        await asyncio.gather(read, return_exceptions=True)
                if not line:
                    return
                if len(line) > MAX_LINE + 1 or not line.endswith(b"\n"):
                    raise ValueError("invalid RPC frame")
                packet = json.loads(line)
                request_id, method = packet["id"], packet.get("method")
                if (packet.get("jsonrpc") != "2.0" or type(request_id) is not int or request_id < 1):
                    raise ValueError("invalid RPC message")
                if method == "initialize" and poll is None:
                    if packet["params"] != {"protocol_version": 1, "plugin_id": SOURCE}:
                        raise ValueError("invalid Graph initialization")
                    self.sequence = request_id
                    self.send(request_id, result={"protocol_version": 1, "capabilities": ["events", "projections", "actions"]})
                    poll = asyncio.create_task(self.poll())
                elif method == "shutdown" and poll is not None:
                    self.send(request_id, result={"accepted": True})
                    return
                elif method == "action.invoke" and poll is not None:
                    self.sequence = max(self.sequence, request_id)
                    invocation = packet["params"]
                    args = invocation.get("arguments", {})
                    ident = invocation.get("invocation_id", "")
                    if (invocation.get("action") != "rerun_node" or not re.fullmatch(r"[a-f0-9]{32}", ident)
                            or set(args) != {"project", "node", "expected_status", "expected_attempt"}
                            or not isinstance(args["project"], str) or not PROJECT_ID.fullmatch(args["project"])
                            or not isinstance(args["node"], str) or not NODE_ID.fullmatch(args["node"])
                            or args["expected_status"] != "rework" or type(args["expected_attempt"]) is not int
                            or args["expected_attempt"] < 1):
                        raise ValueError("invalid Graph rerun invocation")
                    data = json.dumps(invocation, sort_keys=True, separators=(",", ":")).encode()
                    directory = Path("action-receipts")
                    directory.mkdir(mode=0o700, exist_ok=True)
                    if directory.is_symlink():
                        raise ValueError("invalid receipt directory")
                    path = directory / (ident + ".json")
                    with path.open("xb") as output:
                        output.write(data)
                    self.send(request_id, result={"output_ref": {"path": str(path),
                                                                  "sha256": hashlib.sha256(data).hexdigest()}})
                elif method is None and self.pending and request_id == self.pending[0]:
                    self.pending[1].set_result(packet.get("result"))
                else:
                    raise ValueError("unexpected Graph RPC message")
        finally:
            if poll is not None:
                poll.cancel()
                await asyncio.gather(poll, return_exceptions=True)


async def main(controller, workspace):
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=MAX_LINE + 1)
    transport, _ = await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer)
    try:
        await Graph(controller, Path(workspace), sys.stdout.buffer).serve(reader)
    finally:
        transport.close()


if __name__ == "__main__":
    try:
        asyncio.run(main(*sys.argv[1:]))
    except (OSError, ValueError, KeyError, TypeError, TimeoutError):
        sys.exit(1)
