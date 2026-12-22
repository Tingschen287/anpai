#!/usr/bin/env bash
# Run the committed smoke suite on this Mac and report its result on the commit.
set -euo pipefail
umask 077

repo=Tingschen287/anpai
root="$(CDPATH= cd -- "$(dirname "$0")/../.." && pwd)"
if [[ $# -ne 2 || -z "$2" ]]; then
  # Keep the existing diagnostic for an unknown local SHA without contacting
  # GitHub. The missing fixture is still an error regardless of the ref.
  if [[ $# -eq 1 && "$1" =~ ^[0-9a-fA-F]{4,40}$ ]] &&
      { [[ ! "$1" =~ ^[0-9]+$ ]] || [[ "${#1}" -eq 40 ]]; } &&
      ! git -C "$root" rev-parse --verify --quiet "$1^{commit}" >/dev/null 2>&1; then
    echo "local-ci: unknown commit $1" >&2
  fi
  echo "local-ci: an absolute isolated project copy is required" >&2
  echo "Usage: $0 <PR number|commit SHA> <absolute isolated project copy in /tmp>" >&2
  exit 2
fi

ref=$1
project_copy=$2
python="$HOME/.local/bin/python3.12"
if [[ ! -x "$python" ]]; then
  echo "local-ci: missing Python 3.12 at ~/.local/bin/python3.12" >&2
  exit 2
fi
if ! "$python" -I "$root/scripts/checks/controller_tests.py" --check-fixture "$project_copy"; then
  echo "local-ci: an isolated project copy is required; refusing to run smoke" >&2
  exit 2
fi
if [[ "$ref" =~ ^[0-9]+$ && "${#ref}" -lt 40 ]]; then
  pr=$ref
  ref="$(gh pr view "$pr" --repo "$repo" --json headRefOid --jq .headRefOid)"
  if [[ ! "$ref" =~ ^[0-9a-f]{40}$ ]]; then
    echo "local-ci: PR #$pr did not return a head SHA" >&2
    exit 2
  fi
  if ! git -C "$root" cat-file -e "$ref^{commit}" 2>/dev/null; then
    git -C "$root" fetch --no-tags --no-write-fetch-head origin "refs/pull/$pr/head"
  fi
elif [[ ! "$ref" =~ ^[0-9a-fA-F]{4,40}$ ]]; then
  echo "local-ci: expected a PR number or commit SHA" >&2
  exit 2
fi

if ! sha="$(git -C "$root" rev-parse --verify --quiet "$ref^{commit}")" ||
    [[ "$sha" != "$(printf '%s' "$ref" | tr A-F a-f)"* ]]; then
  echo "local-ci: unknown commit $ref" >&2
  exit 2
fi

if [[ -n "${ANPAI_TEST_TMP_ROOT+x}" ]]; then
  temporary_root="$("$python" -I "$root/core/testing/safe_temp.py")" || exit 2
  log_dir="$(/usr/bin/mktemp -d "$temporary_root/anpai-local-ci-log.XXXXXX")" || exit 2
  [[ -d "$log_dir" && ! -L "$log_dir" ]] || exit 2
else
  temporary_root=/private/tmp
  [[ -d "$temporary_root" ]] || temporary_root=/tmp
  log_dir="$HOME/ai/tmp/local-ci"
  mkdir -p "$log_dir"
fi
log="$log_dir/$sha.log"
tmp="$(mktemp -d "$temporary_root/anpai-local-ci.XXXXXX")"
tree="$tmp/tree"
run_log="$tmp/smoke.log"
worker=
stage=worktree

owned_processes() {
  local snapshot
  [[ -n "$worker" ]] || return 0
  snapshot="$(LC_ALL=C ps -axo pid=,pgid=,stat=,command=)" || return 1
  # Detached service probes still start through this run's absolute venv path.
  awk -v group="$worker" -v venv="$tree/.venv-dev/" '
    $3 !~ /^Z/ && ($2 == group || index($4, venv) == 1) {print $1}
  ' <<<"$snapshot"
}

stop_workers() {
  local pids pid
  pids="$(owned_processes)" || return 1
  [[ -n "$pids" ]] || return 0

  # Let Python probes run their own finally handlers before forcing cleanup.
  while IFS= read -r pid; do kill -INT "$pid" 2>/dev/null || true; done <<<"$pids"
  for _ in 1 2 3 4 5; do
    sleep 1
    pids="$(owned_processes)" || return 1
    [[ -n "$pids" ]] || return 0
  done
  while IFS= read -r pid; do kill -KILL "$pid" 2>/dev/null || true; done <<<"$pids"
  sleep 1
  pids="$(owned_processes)" || return 1
  [[ -z "$pids" ]]
}

finish() {
  local result=$? state=failure description cleanup_ok=1
  trap '' HUP INT TERM

  if ! stop_workers; then
    echo "local-ci: worker cleanup failed" >&2
    cleanup_ok=0
  fi
  if [[ -e "$tree/.git" ]] && ! git -C "$root" worktree remove --force "$tree"; then
    echo "local-ci: worktree cleanup failed: $tree" >&2
    cleanup_ok=0
  fi
  if [[ -f "$run_log" ]]; then
    if [[ -n "${ANPAI_TEST_TMP_ROOT+x}" ]]; then
      if ! /bin/ln "$run_log" "$log"; then
        echo "local-ci: could not save log: $log" >&2
        cleanup_ok=0
      fi
    elif ! mv -f "$run_log" "$log"; then
      echo "local-ci: could not save log: $log" >&2
      cleanup_ok=0
    fi
  fi
  if [[ "$cleanup_ok" -eq 1 ]]; then
    if ! rm -rf -- "${tmp:?}"; then
      echo "local-ci: temporary directory cleanup failed: $tmp" >&2
      cleanup_ok=0
    fi
  fi

  if [[ "$cleanup_ok" -eq 0 ]]; then
    if [[ "$result" -eq 0 ]]; then result=1; fi
    description="Local CI cleanup failed"
  elif [[ "$result" -eq 0 ]]; then
    state=success
    description="$(awk '
      /^== contracts[.]test_contracts ==$/ { in_contracts=1; next }
      /^== tests ==$/ { in_contracts=0 }
      in_contracts && /^Ran [0-9]+ test/ { contracts=$2 }
      $1=="合计:" { python=$2; skips=$NF }
      /^.*Test run with [0-9]+ tests? in .* passed/ {
        sub(/^.*Test run with /, ""); swift=$1
      }
      END {
        if (contracts != "" && python != "" && swift != "") {
          printf "Smoke passed: %d contract, %d Python (%d skipped), %d Swift", contracts, python, skips, swift
        } else {
          print "Smoke passed"
        }
      }
    ' "$log")"
  elif [[ "$result" -ge 128 ]]; then
    description="Local CI interrupted"
  else
    description="$(awk '
      /^== Python environment ==$/ { point="Python environment" }
      /^== CLI fixture preflight ==$/ { point="CLI fixture preflight" }
      /^== contracts[.]test_contracts ==$/ { point="contract tests" }
      /^-- tests(\/[A-Za-z0-9_.\/-]+)?$/ { point=$2 }
      /^== deps ==$/ { point="dependency check" }
      /^== \/v1\/status ==$/ { point="status probe" }
      /^== swift build ==$/ { point="Swift build" }
      /^== swift test / { point="Swift tests" }
      END { print "Smoke failed: " (point ? point : fallback) }
    ' fallback="$stage" "$log")"
  fi

  if ! gh api "repos/$repo/statuses/$sha" \
      -f "state=$state" -f context=local/smoke -f "description=$description" \
      --jq '{context, state, description}'; then
    echo "local-ci: could not publish local/smoke for $sha" >&2
  fi
  echo "local-ci: log $log"
  exit "$result"
}
trap finish EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

git -C "$root" worktree add --detach "$tree" "$sha" >"$run_log" 2>&1
stage=smoke
echo "local-ci: running $sha (log will be saved to $log)"

run_smoke() {
  cd "$tree"
  echo "== Python environment =="
  "$python" -m venv .venv-dev
  HOME="$tmp" NETRC=/dev/null PIP_CONFIG_FILE=/dev/null \
    .venv-dev/bin/python -m pip --isolated install --disable-pip-version-check --no-cache-dir \
    --no-input --keyring-provider disabled -r requirements-dev.txt

  echo "== CLI fixture preflight =="
  local fixtures="$tmp/bin" cli
  mkdir "$fixtures"
  cat >"$fixtures/cli-fixture" <<'FIXTURE'
#!/bin/sh
[ "$#" -eq 1 ] && [ "$1" = --version ] || exit 99
printf '%s\n' 'local-ci fixture 1.0'
FIXTURE
  chmod +x "$fixtures/cli-fixture"
  for cli in claude codex grok kimi opencode; do
    ln -s cli-fixture "$fixtures/$cli"
  done
  export PATH="$fixtures:$PATH"
  .venv-dev/bin/python - "$fixtures" <<'PY'
import sys
from pathlib import Path

from core.connectors.service import CLIProbe
from core.connectors.wiring import _command, _search_directories

fixtures = Path(sys.argv[1])
for cli, directory in (
    ("claude", ".local/bin"),
    ("codex", ".local/bin"),
    ("grok", ".grok/bin"),
    ("kimi", ".kimi-code/bin"),
    ("opencode", ".opencode/bin"),
):
    command = (_command(cli, directory)[0] if cli == "claude"
               else CLIProbe(cli, cli, _search_directories(directory))._find()[0])
    if command != str(fixtures / cli):
        sys.exit(f"{cli} did not resolve to its fixture")
    print(f"{cli}: fixture")
PY

  bash scripts/checks/smoke.sh
}

# Give the worker its own process group, including when invoked from a terminal.
set -m
(
  unset ANPAI_WINDOW_TESTS ANPAI_CLAUDE_COMMAND ANPAI_PACKAGE_TEST_APP PYTHONHOME PYTHONPATH
  export TMPDIR="$tmp" PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
  export PROJECTCTL_REAL_PROJECT="$project_copy"
  run_smoke
) >>"$run_log" 2>&1 &
worker=$!
wait "$worker"
