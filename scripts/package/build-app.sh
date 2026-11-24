#!/usr/bin/env bash
# Build a self-contained application bundle apart from the local Python 3.12 runtime.
set -euo pipefail
root="$(CDPATH= cd -- "$(dirname "$0")/../.." && pwd -P)"
output="${1:-$root/mac/.build/Anpai.app}"
case "$output" in */Anpai.app) ;; *) echo "输出路径必须以 /Anpai.app 结尾" >&2; exit 2 ;; esac
mkdir -p "$(dirname "$output")"
output="$(CDPATH= cd -- "$(dirname "$output")" && pwd -P)/Anpai.app"
staging="$(mktemp -d "$(dirname "$output")/.anpai-build.XXXXXXXX")"
trap 'rm -rf "$staging"' EXIT

(cd "$root/mac" && scripts/check-liang.sh && \
    swift build -c release --disable-automatic-resolution --disable-keychain --disable-netrc)
bin_dir="$(cd "$root/mac" && swift build -c release --disable-automatic-resolution --disable-keychain --disable-netrc --show-bin-path)"
app="$staging/Anpai.app"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources/contracts" "$app/Contents/Resources/bin" "$app/Contents/Resources/libexec"
cp "$root/mac/Resources/Info.plist" "$app/Contents/Info.plist"
cp "$root/mac/Resources/AppIcon.icns" "$app/Contents/Resources/AppIcon.icns"
cp "$root/mac/Resources/service-launch.py" "$app/Contents/Resources/service-launch.py"
cp "$bin_dir/Anpai" "$app/Contents/MacOS/Anpai"
rsync -a --exclude='__pycache__' --exclude='*.pyc' "$root/core/" "$app/Contents/Resources/core/"
cp "$root/contracts/openapi.json" "$root/contracts/store.sql" \
    "$root/contracts/plugin-manifest.schema.json" "$root/contracts/plugin-rpc.schema.json" \
    "$app/Contents/Resources/contracts/"
# Copy only source and declarations. Never ship user input or a persisted cursor.
plugin="$app/Contents/Resources/plugins/dingtalk"
mkdir -p "$plugin"
cp "$root/plugins/dingtalk/manifest.json" "$root/plugins/dingtalk/mapping.py" \
    "$root/plugins/dingtalk/upstream.py" "$plugin/"
# The packaged adapter has no selectable real upstream, even if that stub changes later.
if [ "$(grep -Fxc '    parser.add_argument("--adapter", choices=("offline", "real"), default="offline")' \
    "$root/plugins/dingtalk/plugin.py" || true)" != 1 ]; then
    echo "钉钉插件入口已变化，请检查离线模式" >&2
    exit 1
fi
sed 's/choices=("offline", "real")/choices=("offline",)/' \
    "$root/plugins/dingtalk/plugin.py" > "$plugin/plugin.py"
: > "$plugin/synthetic.ndjson"
plugin="$app/Contents/Resources/plugins/schedule"
mkdir -p "$plugin"
cp "$root/plugins/schedule/manifest.json" "$root/plugins/schedule/plugin.py" "$plugin/"
cp "$root/bin/anpai" "$app/Contents/Resources/libexec/anpai"
cp "$root/mac/Resources/anpai" "$app/Contents/Resources/bin/anpai"
# SwiftPM resource bundles, if any, are looked up from the app Resources directory.
for bundle in "$bin_dir"/*.bundle; do
    if [ -d "$bundle" ]; then ditto "$bundle" "$app/Contents/Resources/$(basename "$bundle")"; fi
done
codesign --force --sign "${ANPAI_SIGN_IDENTITY:--}" "$app"
codesign --verify --deep --strict "$app"
rm -rf "$output"
mv "$app" "$output"
echo "已生成 $output"
