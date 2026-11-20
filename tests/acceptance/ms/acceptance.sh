#!/bin/bash
# Run the headless acceptance cases against a prepared, frozen product checkout.
set -euo pipefail

if [[ $# -lt 1 || $# -gt 2 ]]; then
    printf '用法：bash %s <冻结提交的产品目录> [测试点编号]\n' "$0" >&2
    exit 2
fi
python312=${PYTHON312:-$(command -v python3.12 || true)}
if [[ "$python312" != /* || ! -x "$python312" ]]; then
    printf '环境缺少 Python 3.12。请用 PYTHON312 指定绝对路径。\n' >&2
    exit 2
fi
draft_dir=$(cd -- "$(dirname -- "$0")" && pwd -P)
exec /usr/bin/env -i PATH=/usr/bin:/bin:/usr/sbin:/sbin LC_ALL=C \
    "$python312" -I -B "$draft_dir/acceptance.py" "$@"
