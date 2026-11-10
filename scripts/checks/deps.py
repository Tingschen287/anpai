#!/usr/bin/env python3
"""静态检查依赖规矩。

- ``core`` 下的文件不能 import ``plugins``。
- ``plugins`` 下的文件不能 import ``core``。
- 除 ``core/store.py`` 和 ``core/store/`` 外，不能 import ``sqlite3`` 或其底层扩展。

只认 AST 里的 import，以及 ``__import__`` / ``importlib.import_module`` 的字符串常量。
不扫描 ``contracts/``（契约测试要 import sqlite3 核对 store.sql）、``tests/``
（单测和本检查的反例），也不进入点开头的目录（``.venv-dev`` 里是第三方包）。
"""
from __future__ import annotations

import argparse
import ast
import os
import sys
from pathlib import Path

SKIP_TOP = {"contracts", "tests"}
PLUGINS = "core 不能 import plugins"
PLUGIN_CORE = "plugins 不能 import core"
SQLITE = "只有 core/store 可以 import sqlite3"


def _sqlite_allowed(rel: Path) -> bool:
    parts = rel.parts
    return len(parts) >= 2 and parts[0] == "core" and parts[1] in {"store", "store.py"}


def _matches(name: str, root: str) -> bool:
    return name == root or name.startswith(root + ".")


def _imported_names(tree: ast.AST) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend((node.lineno, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.append((node.lineno, node.module))
        elif isinstance(node, ast.Call) and node.args:
            func = node.func
            called = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
            arg = node.args[0]
            if called in {"__import__", "import_module"} and isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                found.append((node.lineno, arg.value))
    return found


def _violations_in(path: Path, rel: Path) -> list[str]:
    try:
        source = path.read_text(encoding="utf-8")
    except UnicodeError as exc:
        return [f"{rel.as_posix()}:1: 无法读取，不能检查 import ({exc})"]
    try:
        tree = ast.parse(source, filename=str(rel))
    except SyntaxError as exc:
        return [f"{rel.as_posix()}:{exc.lineno or 1}: 无法解析，不能检查 import"]
    lines: list[str] = []
    for lineno, name in _imported_names(tree):
        where = f"{rel.as_posix()}:{lineno}"
        if rel.parts[0] == "core" and _matches(name, "plugins"):
            lines.append(f"{where}: {PLUGINS}")
        if rel.parts[0] == "plugins" and _matches(name, "core"):
            lines.append(f"{where}: {PLUGIN_CORE}")
        if (_matches(name, "sqlite3") or _matches(name, "_sqlite3")) and not _sqlite_allowed(rel):
            lines.append(f"{where}: {SQLITE}")
    return lines


def iter_python(root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(name for name in dirnames if not name.startswith("."))
        rel_dir = Path(dirpath).relative_to(root)
        if rel_dir.parts[:1] and rel_dir.parts[0] in SKIP_TOP:
            dirnames[:] = []
            continue
        for name in sorted(filenames):
            if name.endswith(".py"):
                yield Path(dirpath) / name


def check(root: Path) -> list[str]:
    found: set[str] = set()
    for path in iter_python(root):
        rel = path.relative_to(root)
        found.update(_violations_in(path, rel))
    return sorted(found)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="检查 core 与 plugins 依赖边界，且只有 core/store 引用 sqlite3。")
    parser.add_argument("root", nargs="?", type=Path)
    args = parser.parse_args(argv)
    root = (args.root or Path(__file__).resolve().parents[2]).resolve()
    if not root.is_dir():
        print(f"deps: 目录不存在: {root}", file=sys.stderr)
        return 2
    found = check(root)
    if found:
        print("\n".join(found))
        return 1
    print("deps: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
