#!/usr/bin/env bash
# 冒烟：契约测试、tests/ 单元测试、依赖规矩、/v1/status、Swift 构建及无窗口测试。
# 任一失败退出非零。合并门槛入口：scripts/checks/local-ci.sh。
#
# 直接运行本脚本前先装开发依赖：
#   ~/.local/bin/python3.12 -m venv .venv-dev
#   .venv-dev/bin/python -m pip install -r requirements-dev.txt
#   PROJECTCTL_REAL_PROJECT=/private/tmp/project-copy bash scripts/checks/smoke.sh
# 合并门槛：scripts/checks/local-ci.sh PR_OR_SHA /private/tmp/project-copy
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
# 普通假 CLI 用例不继承 CI；专门的拒绝用例会自行设置。
# 烟测始终用假连接器，不继承真测和打包 App 开关。
unset PYTHONPATH CI ANPAI_CLAUDE_COMMAND ANPAI_TEST_MODE ANPAI_PACKAGE_TEST_APP ANPAI_WINDOW_TESTS
unset ANPAI_RUNTIME_DIR
for flag in ${!ANPAI_REAL_@} ${!ANPAI_M1_REAL_@} ${!ANPAI_M2_REAL_@}; do
  unset "$flag"
done
export PYTHONDONTWRITEBYTECODE=1

# Any test reaching a model CLI through the inherited PATH missed its fixture.
# Keep the guard active through Swift and check its log even if a test ignores
# the command's exit code or the suite fails for another reason.
guard="$(mktemp -d)"
finish() {
  local status=$? cli
  if [[ -s "$guard/bypassed" ]]; then
    while IFS= read -r cli; do
      echo "smoke: CLI bypass: $cli" >&2
    done < "$guard/bypassed"
    status=1
  fi
  rm -rf -- "$guard"
  if [[ "$status" -eq 0 ]]; then
    echo "smoke: ok"
  fi
  exit "$status"
}
trap finish EXIT
cat > "$guard/cli-guard" <<'SH'
#!/bin/sh
printf '%s\n' "${0##*/}" >> "${0%/*}/bypassed"
exit 99
SH
chmod +x "$guard/cli-guard"
for cli in claude codex grok kimi; do
  ln -s cli-guard "$guard/$cli"
done
export PATH="$guard:$PATH"

echo "== contracts.test_contracts =="
"$PY" -m unittest contracts.test_contracts

echo "== tests =="
# tests/core/<x>/ 不是包，discover -s tests 看不到，所以逐组单独跑。
# tests/acceptance/ 不在任何组里（产品未完成前它本该失败，单独跑）。
# test_groups.py 列出组；有测试文件落在组外就非零。
groups=()
while IFS= read -r g; do groups+=("$g"); done < <("$PY" "$ROOT/scripts/checks/test_groups.py")
"$PY" "$ROOT/scripts/checks/test_groups.py" >/dev/null
tests_log="$guard/tests.log"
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

echo "== project-control/tests =="
"$PY" "$ROOT/scripts/checks/controller_tests.py"

echo "== deps =="
"$PY" "$ROOT/scripts/checks/deps.py"

echo "== /v1/status =="
# The service uses a Unix socket; keep only this probe's temp path short.
(
  probe_tmp="$(mktemp -d /tmp/anp.XXXXXX)"
  trap 'rm -rf -- "$probe_tmp"' EXIT
  TMPDIR="$probe_tmp" "$PY" "$ROOT/scripts/checks/status_probe.py"
)

echo "== swift build =="
# Keep SwiftPM output out of the source tree; callers may supply an offline cache copy.
swift_scratch="${ANPAI_SWIFT_SCRATCH:-$guard/swift-build}"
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
  swift build --disable-automatic-resolution --scratch-path "$swift_scratch" --build-tests --disable-keychain --disable-netrc \
    -Xswiftc -F -Xswiftc "$frameworks" \
    -Xswiftc -Xfrontend -Xswiftc -disable-cross-import-overlays \
    -Xlinker -F -Xlinker "$frameworks" -Xlinker -rpath -Xlinker "$frameworks"

  # Explicit allowlist: never execute InteractionTests, even if window tests are enabled outside smoke.
  suites=(APIClientTests ChatImageInputTests ContrastTests ConversationTests EmptySessionUXTests LayoutTests LocalServiceTests
    M2InterfaceTests M3EventTests MetricsTests PreferencesTests ProjectStoreTests
    QuotaSnapshotTests QuotaStateTests ReadServiceClientTests SourceBoundaryTests TestScratchTests
    WorkspaceWizardTests)
  # M4 无窗口套件（m4_accept 评审补入）。含两个 Live 套件：它们用 ANPAI_CONTRACT_PYTHON
  # 起本机假服务，不开窗口，不碰真实 CLI（PATH 上的守卫兜底）。
  suites+=(M4GraphEvidenceTests M4PanelLimitIsolationTests M4PanelLimitIsolationLiveTests
    M4PanelTitleValidationTests M4PlanDraftSwitchTests M4PluginActionTests M4PluginActionLiveTests
    M4PluginSettingsTests M4SidebarPanelTests)
  suite_pattern="$(IFS='|'; echo "${suites[*]}")"
  swift_log="$(mktemp)"
  trap 'rm -f "$swift_log"' EXIT
  swift_started=$SECONDS
  echo "== swift test (无窗口测试类) =="
  env -u ANPAI_WINDOW_TESTS ANPAI_CONTRACT_PYTHON="$PY" \
    swift test --skip-build --scratch-path "$swift_scratch" --disable-xctest --disable-automatic-resolution --disable-keychain --disable-netrc \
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
