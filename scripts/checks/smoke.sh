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
"$PY" -m unittest discover -s tests

echo "== deps =="
"$PY" "$ROOT/scripts/checks/deps.py"

echo "== /v1/status =="
"$PY" "$ROOT/scripts/checks/status_probe.py"

if [[ -n "${GITHUB_ACTIONS:-}" ]]; then
  echo "SKIP swift: GitHub Actions 不跑 swift build"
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
    swift build --disable-automatic-resolution --disable-keychain --disable-netrc
  )
fi

echo "smoke: ok"
