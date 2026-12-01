"""Store is the only SQLite writer. Backend modules call Store methods; the few
functions allowed to touch the connection are named in ALLOWED and stay read-only."""
import ast
import re
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
BACKEND = ROOT / "core" / "backend"
# The only backend functions allowed to hold the connection, each read-only:
# `events.rows` is the SELECT bridge; `binding` steers a savepoint around Store calls.
ALLOWED = {"events.py": {"rows"}, "binding.py": {"assignment_admission", "queued_snapshot"}}
PRIVATE = {"_conn"}
SQL_CALLS = {"execute", "executemany", "executescript"}
WRITE_SQL = re.compile(r"\b(INSERT INTO|UPDATE \w+ SET|DELETE FROM|REPLACE INTO|CREATE (UNIQUE )?(TABLE|INDEX|TRIGGER|VIEW)"
                       r"|DROP (TABLE|INDEX|TRIGGER|VIEW)|ALTER TABLE|PRAGMA \w+\s*=)", re.IGNORECASE)
MESSAGE = "backend 不得直接访问 SQLite（{}）；读用 events.rows，写用 Store 方法"


def _parents(tree):
    parents = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    return parents


def _function(node, parents):
    while node in parents and not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        node = parents[node]
    return getattr(node, "name", None)


def _touch(node):
    """How `node` reaches the connection, or None."""
    if isinstance(node, ast.Attribute) and node.attr in PRIVATE:
        return "." + node.attr
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in SQL_CALLS:
        return "." + node.func.attr + "("
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id in ("getattr", "hasattr", "setattr") and len(node.args) > 1
            and isinstance(node.args[1], ast.Constant) and node.args[1].value in PRIVATE):
        return node.func.id + "(…, '_conn')"
    return None


def _parse(root):
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        yield rel, ast.parse(path.read_text(encoding="utf-8"), filename=rel)


def violations(root=BACKEND):
    """Connection access and SQL calls in backend modules outside ALLOWED, one line each."""
    found = {}
    for rel, tree in _parse(root):
        allowed = ALLOWED.get(rel, ())
        parents = _parents(tree)
        for node in ast.walk(tree):
            kind = _touch(node)
            if kind and _function(node, parents) not in allowed:
                found.setdefault((rel, node.lineno), []).append(kind)
    return [f"{rel}:{line}: {MESSAGE.format(', '.join(sorted(set(kinds))))}"
            for (rel, line), kinds in sorted(found.items())]


def allowlist_drift(root=BACKEND):
    """ALLOWED entries must exist, still touch the connection and hold no write SQL."""
    problems = []
    for rel, names in ALLOWED.items():
        functions = {}
        for name, tree in _parse(root):
            if name == rel:
                functions = {node.name: node for node in ast.walk(tree)
                             if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
        for name in sorted(names):
            node = functions.get(name)
            if node is None:
                problems.append(f"{rel}: 白名单函数 {name} 不存在")
                continue
            if not any(_touch(item) for item in ast.walk(node)):
                problems.append(f"{rel}: 白名单函数 {name} 已不碰连接，应从白名单删除")
            for item in ast.walk(node):
                if isinstance(item, ast.Constant) and isinstance(item.value, str) and WRITE_SQL.search(item.value):
                    problems.append(f"{rel}:{item.lineno}: 白名单函数 {name} 含写语句 {item.value.strip()[:40]}")
    return sorted(problems)


class WriteBoundaryTests(unittest.TestCase):
    def test_backend_reaches_sqlite_only_through_the_allowlist(self):
        self.assertEqual(violations(), [])

    def test_allowlisted_functions_exist_stay_in_use_and_read_only(self):
        self.assertEqual(allowlist_drift(), [])

    def test_detector_names_each_offending_line_and_ignores_store_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.write(root / "m5_routes.py", "def finish(store):\n"
                        "    store._conn.execute(\"UPDATE action_invocations SET output_ref=? WHERE id=?\", (ref, i))\n")
            self.write(root / "memory_actions.py", "def finish(store):\n    db = store._conn\n"
                        "    changed = db.execute(\"UPDATE action_invocations SET output_ref=? WHERE id=?\", (ref, i))\n")
            self.write(root / "late.py", "def late(store):\n    conn = getattr(store, '_conn')\n"
                        "    conn.execute('SELECT 1')\n    return store.get_action_invocation(i)\n")
            self.write(root / "clean.py", "def f(store, connector):\n"
                        "    return store.finish_local_action(i, 'succeeded', output_ref=ref)\n")
            self.assertEqual(violations(root), [
                "late.py:2: " + MESSAGE.format("getattr(…, '_conn')"),
                "late.py:3: " + MESSAGE.format(".execute("),
                "m5_routes.py:2: " + MESSAGE.format("._conn, .execute("),
                "memory_actions.py:2: " + MESSAGE.format("._conn"),
                "memory_actions.py:3: " + MESSAGE.format(".execute("),
            ])

    def test_allowlist_drift_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.write(root / "events.py", "def rows(store, sql):\n"
                        "    return [dict(r) for r in store._conn.execute('DELETE FROM events')]\n"
                        "\n\ndef other(store):\n    return store._conn\n")
            self.write(root / "binding.py", "def assignment_admission(self):\n"
                        "    return self.store.link_event(i, {})\n")
            self.assertEqual(violations(root), ["events.py:6: " + MESSAGE.format("._conn")])
            self.assertEqual(allowlist_drift(root), [
                "binding.py: 白名单函数 assignment_admission 已不碰连接，应从白名单删除",
                "binding.py: 白名单函数 queued_snapshot 不存在",
                "events.py:2: 白名单函数 rows 含写语句 DELETE FROM events",
            ])

    def write(self, path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
