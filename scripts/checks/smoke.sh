#!/usr/bin/env bash
# 冒烟：契约测试、tests/ 单元测试、依赖规矩、/v1/status、本机 swift build。
# 任一失败退出非零。GitHub Actions 里跳过 Swift；本机不跳过。
#
# 本机先装开发依赖（与 CI 同一份 requirements-dev.txt）：
#   ~/.local/bin/python3.12 -m venv .venv-dev
#   .venv-dev/bin/python -m pip install -r requirements-dev.txt
set -euo pipefail

ROOT="$(CDPATH= cd -- "$(dirname "$0")/../.." && pwd)"
cd "$ROOT"

PY="$ROOT/.venv-dev/bin/python"
if [[ ! -x "$PY" ]]; then
  echo "smoke: 没有 .venv-dev。先安装：" >&2
  echo "  ~/.local/bin/python3.12 -m venv .venv-dev" >&2
  echo "  .venv-dev/bin/python -m pip install -r requirements-dev.txt" >&2
  exit 1
fi

# 不用外部环境的 PYTHONPATH，避免再捡到 uv 缓存里的 jsonschema。
unset PYTHONPATH
export PYTHONDONTWRITEBYTECODE=1

echo "== contracts.test_contracts =="
"$PY" -m unittest contracts.test_contracts

echo "== tests =="
# tests/core/<x>/ 不是包，discover -s tests 看不到，所以逐组单独跑。
# tests/acceptance/ 不在任何组里（产品未完成前它本该失败，单独跑）。
# test_groups.py 列出组；有测试文件落在组外就非零。
groups=()
while IFS= read -r g; do groups+=("$g"); done < <("$PY" "$ROOT/scripts/checks/test_groups.py")
"$PY" "$ROOT/scripts/checks/test_groups.py" >/dev/null
tests_log="$(mktemp)"
trap 'rm -f "$tests_log"' EXIT
summary=()
total=0
skipped_total=0
for g in "${groups[@]}"; do
  echo "-- ${g}"
  if ! "$PY" -m unittest discover -s "$g" 2>&1 | tee "$tests_log"; then
    echo "smoke: ${g} 失败" >&2
    exit 1
  fi
  n="$(sed -n 's/^Ran \([0-9][0-9]*\) test.*/\1/p' "$tests_log" | tail -n1)"
  s="$(sed -n 's/.*skipped=\([0-9][0-9]*\).*/\1/p' "$tests_log" | tail -n1)"
  if [[ -z "$n" || "$n" -eq 0 ]]; then
    echo "smoke: ${g} 没跑到任何测试" >&2
    exit 1
  fi
  s="${s:-0}"
  summary+=("${g}: ${n}（跳过 ${s}）")
  total=$((total + n))
  skipped_total=$((skipped_total + s))
done
echo "== tests 各组 =="
printf '  %s\n' "${summary[@]}"
echo "  合计: ${total}（跳过 ${skipped_total}）"

echo "== deps =="
"$PY" "$ROOT/scripts/checks/deps.py"

echo "== /v1/status =="
"$PY" "$ROOT/scripts/checks/status_probe.py"

if [[ -n "${GITHUB_ACTIONS:-}" ]]; then
  echo "SKIP swift: GitHub Actions 不跑 Swift 构建与测试"
else
  echo "== swift build =="
  # mac/scripts/check-liang.sh 钉住量仓提交。显式 ANPAI_LIANG_PATH 原样使用。
  # 否则用已经对上这颗提交的检出；对不上就从本机量仓取出该提交再编译。
  pin="$(sed -n 's/^expected=//p' "$ROOT/mac/scripts/check-liang.sh")"
  source_repo="$HOME/ai/05.code/github/Tingschen287/liang"
  liang="${ANPAI_LIANG_PATH:-}"
  pin_ok() {
    [[ -n "${1:-}" ]] && ANPAI_LIANG_PATH="$1" "$ROOT/mac/scripts/check-liang.sh" >/dev/null 2>&1
  }
  if [[ -z "$liang" ]]; then
    sibling=""
    if [[ -f "$ROOT/mac/../../liang/Package.swift" ]]; then
      sibling="$(CDPATH= cd -- "$ROOT/mac/../../liang" && pwd)"
    fi
    if pin_ok "$sibling"; then
      liang="$sibling"
    elif pin_ok "$source_repo"; then
      liang="$source_repo"
    elif [[ -n "$pin" && -d "$source_repo/.git" ]] && git -C "$source_repo" rev-parse --verify --quiet "${pin}^{commit}" >/dev/null; then
      cache="${TMPDIR:-/tmp}/anpai-liang-${pin}"
      if [[ ! -f "${cache}.ok" ]]; then
        rm -rf "$cache"
        mkdir -p "$cache"
        git -C "$source_repo" archive "$pin" | tar -x -C "$cache"
        touch "${cache}.ok"
      fi
      liang="$cache"
      echo "量仓检出不是 ${pin}，用该提交的归档编译"
    elif [[ -n "$sibling" ]]; then
      liang="$sibling"
    elif [[ -f "$source_repo/Package.swift" ]]; then
      liang="$source_repo"
    fi
  fi
  if [[ -n "$liang" ]]; then
    export ANPAI_LIANG_PATH="$liang"
  fi
  echo "swift build ANPAI_LIANG_PATH=${ANPAI_LIANG_PATH:-<Package.swift 默认>}"
  (
    cd "$ROOT/mac"
    frameworks=/Library/Developer/CommandLineTools/Library/Developer/Frameworks
    # Every Swift suite must be reviewed as headless or explicitly excluded.
    suites=(APIClientTests ContrastTests ConversationTests LayoutTests LocalServiceTests
      M2InterfaceTests M3EventTests MetricsTests PreferencesTests ProjectStoreTests
      QuotaSnapshotTests QuotaStateTests ReadServiceClientTests SourceBoundaryTests)
    excluded_suites=(InteractionTests)
    "$PY" - "${suites[*]}" "${excluded_suites[*]}" <<'PY_SWIFT_SUITES'
import re
import subprocess
import sys
from pathlib import Path

allowed, excluded = (set(arg.split()) for arg in sys.argv[1:])
if allowed & excluded:
    sys.exit('smoke: Swift 测试类同时位于运行及排除名单: ' + ', '.join(sorted(allowed & excluded)))

found = set()
types = {'struct_decl', 'class_decl', 'enum_decl', 'actor_decl', 'extension_decl'}
node = re.compile(r'^( *)(?:\(([a-z_]+))')
name = re.compile(r'range=\[.*?\] (?:unbound )?"([^"]+)"')
for path in sorted(Path('Tests').rglob('*.swift')):
    parsed = subprocess.run(['swiftc', '-frontend', '-dump-parse', str(path)],
                            capture_output=True, text=True)
    if parsed.returncode:
        sys.stderr.write(parsed.stderr)
        sys.exit('smoke: 无法检查 Swift 测试类: ' + str(path))
    stack = []
    classes = set()
    for line in parsed.stdout.splitlines():
        match = node.match(line)
        if not match:
            continue
        indent, kind = len(match[1]), match[2]
        while stack and stack[-1][0] >= indent:
            stack.pop()
        item_name = None
        if kind in types or kind == 'func_decl':
            declaration = name.search(line)
            if declaration:
                item_name = declaration[1]
        parent = next((entry for entry in reversed(stack) if entry[1] in types), None)
        if kind in types and item_name:
            if parent and kind != 'extension_decl':
                item_name = parent[2] + '.' + item_name
            if item_name.endswith('Tests'):
                found.add(item_name)
            if kind == 'class_decl':
                classes.add(item_name)
        if kind == 'func_decl' and item_name and item_name.startswith('test') and parent and parent[1] == 'class_decl':
            found.add(parent[2])
        if kind in ('type_unqualified_ident', 'type_qualified_ident') and stack and stack[-1][1] == 'custom_attr':
            attribute = re.search(r'id="(Test|Suite)"', line)
            owner = next((entry for entry in reversed(stack) if entry[1].endswith('_decl')), None)
            if attribute and owner:
                if attribute[1] == 'Suite' and owner[1] in types:
                    found.add(owner[2])
                elif attribute[1] == 'Test' and owner[1] == 'func_decl':
                    found.add(parent[2] if parent else '<top-level @Test ' + owner[2] + '>')
        stack.append((indent, kind, item_name))
    # XCTest subclasses can inherit test methods without declaring any themselves.
    source = path.read_text(encoding='utf-8')
    for declared in re.findall(r'\bclass\s+(\w+)\s*:\s*(?:\w+\.)?XCTestCase\b', source):
        found.update(value for value in classes if value.split('.')[-1] == declared)

unknown = found - allowed - excluded
if unknown:
    sys.exit('smoke: 未分类的 Swift 测试类: ' + ', '.join(sorted(unknown)))
PY_SWIFT_SUITES

    swift build --disable-automatic-resolution --build-tests --disable-keychain --disable-netrc \
      -Xswiftc -F -Xswiftc "$frameworks" \
      -Xswiftc -Xfrontend -Xswiftc -disable-cross-import-overlays \
      -Xlinker -F -Xlinker "$frameworks" -Xlinker -rpath -Xlinker "$frameworks"

    # Never execute InteractionTests, even if window tests are enabled outside smoke.
    suite_pattern="$(IFS='|'; echo "${suites[*]}")"
    swift_log="$(mktemp)"
    trap 'rm -f "$swift_log"' EXIT
    swift_started=$SECONDS
    echo "== swift test (无窗口测试类) =="
    env -u ANPAI_WINDOW_TESTS ANPAI_CONTRACT_PYTHON="$PY" \
      swift test --skip-build --disable-xctest --disable-automatic-resolution --disable-keychain --disable-netrc \
      --disable-prefetching --filter "AnpaiShellTests\.(${suite_pattern})/" \
      -Xswiftc -F -Xswiftc "$frameworks" \
      -Xswiftc -Xfrontend -Xswiftc -disable-cross-import-overlays \
      -Xlinker -F -Xlinker "$frameworks" -Xlinker -rpath -Xlinker "$frameworks" 2>&1 | tee "$swift_log"
    for suite in "${suites[@]}"; do
      if ! grep -F "Suite ${suite} passed" "$swift_log" >/dev/null; then
        echo "smoke: Swift 测试类 ${suite} 未通过或未运行" >&2
        exit 1
      fi
    done
    echo "swift test: ok ($((SECONDS - swift_started))s)"
  )
fi

echo "smoke: ok"
