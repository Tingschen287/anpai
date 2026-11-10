#!/usr/bin/env python3
"""列出 smoke 要跑的测试组，并检查没有测试文件落在组外。

tests/core/<x>/ 不是包，`unittest discover -s tests` 看不到它们，
所以每个目录单独作为一组。tests/acceptance/ 永远排除（它单独跑）。
用法：
  test_groups.py          每行打印一个组目录（相对仓库根），有漏网文件则非零
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TESTS = "tests"
EXCLUDED = {"acceptance", "fixtures", "__pycache__"}


def groups(root: Path = ROOT) -> list[str]:
    result = [TESTS]
    core = root / TESTS / "core"
    if core.is_dir():
        for d in sorted(core.iterdir()):
            if d.is_dir() and d.name not in EXCLUDED:
                result.append(TESTS + "/core/" + d.name)
    return result


def test_files(root: Path = ROOT) -> list[Path]:
    found = []
    for p in sorted((root / TESTS).rglob("test*.py")):
        rel = p.relative_to(root / TESTS).parts
        if not EXCLUDED.intersection(rel[:-1]):
            found.append(p)
    return found


def covered(path: Path, root: Path = ROOT) -> bool:
    """discover 只进入带 __init__.py 的子目录；从组目录往下每层都要是包。"""
    starts = {root / g for g in groups(root)}
    d = path.parent
    while True:
        if d in starts:
            return True
        if d == root / TESTS or not (d / "__init__.py").is_file():
            return False
        d = d.parent


def missed(root: Path = ROOT) -> list[Path]:
    return [p for p in test_files(root) if not covered(p, root)]


def main() -> int:
    bad = missed()
    for g in groups():
        print(g)
    if bad:
        for p in bad:
            print("test_groups: 没被任何组跑到：" + str(p.relative_to(ROOT)), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
