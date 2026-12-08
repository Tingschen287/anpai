"""Adapt the workspace's registry, metadata and ledger checks to bounded reads."""
from functools import cache
from pathlib import Path
import re
import runpy
import stat
import sys

from initialize import BRIEF, DIRECTORIES, system_junk_name


# Workspace AGENTS.md §1 and the generated studio created by initialize.
ROOT_ALLOWED = frozenset((*DIRECTORIES, "README.md", "AGENTS.md", "CLAUDE.md", ".gitignore",
                          ".agents", ".claude", ".codex", ".grok", ".opencode", "tmp", ".hdspctl-audit"))
PROJECT_CODE = re.compile(r"PJ-[0-9]{4}-[0-9]{3}")
PROJECT_NAME = re.compile(r"[^\[\]·\s]+")
FRONTMATTER = re.compile(rb"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.S)
DEFAULT_LEDGER = ("4.eval", "control", "events.jsonl")
METADATA_LIMIT = 1024 * 1024
GRAPH_LIMIT = 50 * 1024 * 1024


@cache
def controller():
    # The controller is shipped alongside plugins in source and in the app.
    # The app bundles the controller's YAML dependency in its vendor folder.
    source = Path(__file__).resolve().parents[2] / "project-control"
    vendor = source / "vendor"
    if not vendor.is_dir():
        return runpy.run_path(str(source / "projectctl.py"))
    sys.path.insert(0, str(vendor))
    try:
        return runpy.run_path(str(source / "projectctl.py"))
    finally:
        sys.path.pop(0)


def mapping(raw):
    rules = controller()
    try:
        return rules["parse_read_graph"](raw)
    except (rules["ReadError"], RecursionError) as exc:
        raise ValueError("invalid metadata mapping") from exc


def metadata(files, path, *, optional=False):
    raw = files.read(path, METADATA_LIMIT)
    if not raw.startswith(b"---") and optional:
        return {}
    match = FRONTMATTER.match(raw)
    if match is None:
        raise ValueError("invalid frontmatter")
    return mapping(match[1])


def check_project_metadata(files, path, *, graph):
    fields = metadata(files, path)
    code = fields.get("code")
    if code is not None or not graph:
        if not isinstance(code, str) or not PROJECT_CODE.fullmatch(code):
            raise ValueError("invalid project code")
        name_zh, name_en = fields.get("name_zh"), fields.get("name_en")
        if not isinstance(name_zh, str) or not PROJECT_NAME.fullmatch(name_zh):
            raise ValueError("invalid project name")
        if not isinstance(name_en, str) or not name_en.strip():
            raise ValueError("invalid project name")
    project_id = fields.get("project-id")
    if graph and (not isinstance(project_id, str) or not project_id.strip()
                  or fields.get("execution-mode") != "graph"
                  or fields.get("risk-tier") not in tuple(controller()["RISK_MIN_ROUTE"])):
        raise ValueError("invalid Graph project fields")
    return code


def check_graph(files, path):
    try:
        graph = mapping(files.read(path, GRAPH_LIMIT))
        nodes = graph.get("nodes")
        if not isinstance(nodes, list) or any(
            not isinstance(node, dict) or not isinstance(node.get("id"), str) for node in nodes
        ):
            raise ValueError("invalid Graph nodes")
    except ValueError:
        yield "frontmatter_invalid", path
        return

    node_ids = [node["id"] for node in nodes]
    if len(set(node_ids)) != len(node_ids):
        yield "number_conflict", path

    rules = controller()
    project = path[:-1]
    try:
        ledger = rules["check_read_relative"](rules["read_event_relative"](graph))
    except (ValueError, rules["ReadError"]):
        yield "chain_hash", (*project, *DEFAULT_LEDGER)
        return

    location = (*project, *ledger)
    if files.path_blocked(location):
        return
    if tuple(ledger) == DEFAULT_LEDGER and not files.exists(location):
        # An uninitialized Graph has no chain to verify (workspace-audit).
        return
    try:
        events = rules["parse_read_events"](files.read(location, GRAPH_LIMIT))
        if not events or rules["read_hash_chain_error"](events) is not None:
            yield "chain_hash", location
    except (ValueError, rules["ReadError"], RecursionError):
        yield "chain_hash", location


def _ignored_root_file(name, info):
    # Only regular files. A directory named .localized or ._notes is still an extra.
    return stat.S_ISREG(info.st_mode) and system_junk_name(name)


def root_extras(files):
    extras = {path for path in files.entries
              if len(path) == 1 and path[0] not in ROOT_ALLOWED
              and not _ignored_root_file(path[0], files.entries[path])}
    studios = {path for path in extras if stat.S_ISDIR(files.entries[path].st_mode)}
    if studios:
        for path, info in files.entries.items():
            root = path[:1]
            if root not in studios or not stat.S_ISREG(info.st_mode) or info.st_size != len(BRIEF):
                continue
            try:
                if files.read(path, len(BRIEF)) == BRIEF:
                    extras.remove(root)
                    studios.remove(root)
            except ValueError:
                continue
    return extras


def inspect_rules(files):
    for path in root_extras(files):
        yield "root_extra", path

    project_codes = set()
    metadata_paths = set()
    for path in files.entries:
        if len(path) == 3 and path[0] == "00.projects" and path[-1] == "work-graph.yaml":
            metadata_paths.add((*path[:-1], "README.md"))
            if not files.path_blocked(path):
                yield from check_graph(files, path)
        elif len(path) == 3 and path[0] == "00.projects" and path[-1] == "README.md":
            metadata_paths.add(path)
        elif path == ("README.md",):
            metadata_paths.add(path)
        elif (len(path) == 3 and path[:2] == ("03.knowledge", "playbook")
              and path[-1].endswith(".md") and path[-1] != "INDEX.md"):
            metadata_paths.add(path)
        elif len(path) == 5 and path[:2] == ("01.assets", "skills") and path[-1] == "SKILL.md":
            metadata_paths.add(path)

    for path in sorted(metadata_paths):
        if files.path_blocked(path):
            continue
        try:
            if path[0] == "00.projects":
                graph = (*path[:-1], "work-graph.yaml") in files.entries
                code = check_project_metadata(files, path, graph=graph)
                if code is not None:
                    if code in project_codes:
                        yield "number_conflict", path
                    project_codes.add(code)
            elif path == ("README.md",):
                metadata(files, path, optional=True)
            else:
                fields = metadata(files, path)
                description = fields.get("description")
                if not isinstance(description, str) or not description.strip():
                    raise ValueError("missing description")
                if path[-1] == "SKILL.md":
                    name = fields.get("name")
                    if not isinstance(name, str) or name != path[-2] or not re.fullmatch(r"[a-z0-9-]{1,63}", name):
                        raise ValueError("invalid skill name")
        except ValueError:
            yield "frontmatter_invalid", path
