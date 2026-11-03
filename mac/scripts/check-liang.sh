#!/usr/bin/env bash
# 校验与 Package.swift 一致的量仓路径、固定提交和参与构建的文件。
set -euo pipefail

expected=98e62e9fdf671ae251f9a943dcecf5717ca0fc76
package_dir="$(cd "$(dirname "$0")/.." && pwd -P)"
liang="${ANPAI_LIANG_PATH:-../../liang}"
case "$liang" in
    /*) ;;
    *) liang="$package_dir/$liang" ;;
esac

if [ ! -f "$liang/Package.swift" ] || ! top="$(git -C "$liang" rev-parse --show-toplevel 2>/dev/null)"; then
    echo "量仓未找到：设置 ANPAI_LIANG_PATH，或把量仓放在与安排仓并列的 ../liang" >&2
    exit 1
fi
liang="$(cd "$liang" && pwd -P)"
top="$(cd "$top" && pwd -P)"
if [ "$liang" != "$top" ]; then
    echo "ANPAI_LIANG_PATH 必须指向量仓根目录" >&2
    exit 1
fi

head="$(git -C "$liang" rev-parse --verify HEAD)"
if [ "$head" != "$expected" ]; then
    echo "量仓提交不匹配：需要 ${expected}，实际 ${head}" >&2
    exit 1
fi

# 量仓的临时文件可与构建无关；只禁止包清单、锁文件和参与构建的目录发生
# 跟踪文件修改或新增文件，避免相同 HEAD 实际编译出不同代码。
changes="$(git -C "$liang" status --porcelain --untracked-files=all -- \
    Package.swift Package.resolved Sources Modules Vendor)"
if [ -n "$changes" ]; then
    echo "量仓的构建文件有未提交或未跟踪的改动，无法复现固定提交" >&2
    exit 1
fi
echo "量仓固定提交校验通过：$head"
