#!/usr/bin/env bash
# Test the release bundle and its service without starting the GUI.
set -euo pipefail
root="$(CDPATH= cd -- "$(dirname "$0")/../.." && pwd -P)"
app="${1:-$root/mac/.build/Anpai.app}"
if [ ! -x "$app/Contents/MacOS/Anpai" ]; then
    echo "找不到 App：${app}；请先运行 scripts/package/build-app.sh" >&2
    exit 1
fi
app="$(CDPATH= cd -- "$(dirname "$app")" && pwd -P)/$(basename "$app")"
cd "$root"
exec env -i HOME="$HOME" PATH=/usr/bin:/bin:/usr/sbin:/sbin \
    ANPAI_PACKAGE_TEST_APP="$app" PYTHONDONTWRITEBYTECODE=1 \
    "$HOME/.local/bin/python3.12" -m unittest discover -s tests/package -p 'test_*.py' -v
