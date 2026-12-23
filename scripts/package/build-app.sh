#!/usr/bin/env bash
# Build a self-contained application bundle using an offline Swift cache and a local Python 3.12 runtime.
set -euo pipefail
root="$(CDPATH= cd -- "$(dirname "$0")/../.." && pwd -P)"
output="${1:-$root/mac/.build/Anpai.app}"
case "$output" in */Anpai.app) ;; *) echo "输出路径必须以 /Anpai.app 结尾" >&2; exit 2 ;; esac
mkdir -p "$(dirname "$output")"
output="$(CDPATH= cd -- "$(dirname "$output")" && pwd -P)/Anpai.app"
staging="$(mktemp -d "$(dirname "$output")/.anpai-build.XXXXXXXX")"
trap 'rm -rf "$staging"' EXIT

# Permit SwiftPM to read its local source-control cache only.
export GIT_ALLOW_PROTOCOL=file GIT_TERMINAL_PROMPT=0
swift_flags=(-c release --product Anpai --disable-automatic-resolution --skip-update
             --disable-prefetching --disable-experimental-prebuilts
             --disable-keychain --disable-netrc --disable-dependency-cache)
if [[ -n "${ANPAI_SWIFT_SCRATCH:-}" ]]; then
    swift_flags+=(--scratch-path "$ANPAI_SWIFT_SCRATCH")
fi
(cd "$root/mac" && scripts/check-liang.sh && swift build "${swift_flags[@]}")
bin_dir="$(cd "$root/mac" && swift build "${swift_flags[@]}" --show-bin-path)"
app="$staging/Anpai.app"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources/contracts" "$app/Contents/Resources/bin" "$app/Contents/Resources/libexec"
cp "$root/mac/Resources/Info.plist" "$app/Contents/Info.plist"
cp "$root/mac/Resources/AppIcon.icns" "$app/Contents/Resources/AppIcon.icns"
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
plugin="$app/Contents/Resources/plugins/dispatch"
mkdir -p "$plugin"
cp "$root/plugins/dispatch/"{manifest.json,plugin.py,policy_adapter.py} "$plugin/"
plugin="$app/Contents/Resources/plugins/schedule"
mkdir -p "$plugin"
cp "$root/plugins/schedule/manifest.json" "$root/plugins/schedule/plugin.py" "$plugin/"
plugin="$app/Contents/Resources/plugins/graph"
mkdir -p "$plugin"
cp "$root/plugins/graph/manifest.json" "$root/plugins/graph/plugin.py" "$plugin/"

# Include only tracked workspace code and skeleton files.
git -C "$root" ls-files -z -- plugins/workspace |
    rsync -a --from0 --files-from=- "$root/" "$app/Contents/Resources/"
test -f "$app/Contents/Resources/plugins/workspace/manifest.json"
test -f "$app/Contents/Resources/plugins/workspace/skeleton/.gitignore"

controller="$app/Contents/Resources/project-control"
mkdir -p "$controller/schemas" "$controller/vendor"
cp "$root/project-control/projectctl.py" "$root/project-control/LICENSE" \
    "$root/project-control/requirements.txt" "$controller/"
cp "$root"/project-control/schemas/*.json "$controller/schemas/"
# projectctl uses yaml.safe_load. Ship PyYAML's portable Python code and license.
package_python="$root/.venv-dev/bin/python"
if [ ! -x "$package_python" ]; then package_python="$HOME/.local/bin/python3.12"; fi
"$package_python" -I -B - "$root" "$app/Contents/Resources" <<'PY'
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path
import re
from shutil import copyfile
import sys

root, resources = map(Path, sys.argv[1:])
if sys.version_info[:2] != (3, 12):
    raise SystemExit("打包需要 Python 3.12")
# The venv supplies build dependencies and is removed with the checkout.
runtime = Path(sys._base_executable).resolve(strict=True)
if runtime.is_relative_to(root) or "\n" in str(runtime):
    raise SystemExit("Python 运行时必须是源码树外不含换行的路径")
(resources / "libexec/python-path").write_text(str(runtime) + "\n", encoding="utf-8")

try:
    package = distribution("PyYAML")
except PackageNotFoundError:
    raise SystemExit("打包需要安装锁定版本的 PyYAML") from None
lock = (root / "requirements-dev.txt").read_text(encoding="utf-8")
pinned = re.search(r"(?m)^PyYAML==([^\s]+)$", lock)
if pinned is None or package.version != pinned[1] or not package.files:
    raise SystemExit("打包需要与 requirements-dev.txt 一致的 PyYAML")
target = resources / "project-control/vendor"
for entry in package.files:
    if (entry.parts[0] == "yaml" and entry.suffix == ".py") or entry.name == "LICENSE":
        destination = target / entry
        destination.parent.mkdir(parents=True, exist_ok=True)
        copyfile(package.locate_file(entry), destination)
if not (target / "yaml/__init__.py").is_file():
    raise SystemExit("打包缺少 PyYAML 源文件")

# Keep the source launchers and adapt the signed copies at build time.
def replace_once(source, old, new):
    if source.count(old) != 1:
        raise SystemExit("打包入口已变化，请更新构建脚本")
    return source.replace(old, new)

# core.api remains responsible for rejecting incomplete or invalid test configuration.
launcher = (root / "mac/Resources/service-launch.py").read_text(encoding="utf-8")
launcher = replace_once(
    launcher, "    args = parser.parse_args()",
    "    parser.add_argument('--test-config', type=Path)\n    args = parser.parse_args()",
)
launcher = replace_once(
    launcher, "    os.chdir(resources)",
    "    test = ['--test-config', str(args.test_config.resolve())] if args.test_config is not None else []\n"
    "    os.chdir(resources)",
)
# A direct headless start may not inherit the GUI's Python environment.
# Prevent writes to the signed resources and imports from user site-packages.
launcher = replace_once(launcher, "[sys.executable, '-m', 'core.api'",
                        "[sys.executable, '-E', '-s', '-B', '-m', 'core.api'")
launcher = replace_once(launcher, "*m3, *signing])", "*m3, *signing, *test])")
(resources / "service-launch.py").write_text(launcher, encoding="utf-8")

cli = (root / "mac/Resources/anpai").read_text(encoding="utf-8")
cli = replace_once(
    cli, 'exec "$ROOT/libexec/anpai" "$@"',
    'IFS= read -r ANPAI_PYTHON < "$ROOT/libexec/python-path" || exit 1\n'
    'export ANPAI_PYTHON\n'
    'exec "$ROOT/libexec/anpai" "$@"',
)
entry = resources / "bin/anpai"
entry.write_text(cli, encoding="utf-8")
entry.chmod(0o755)
PY

cp "$root/bin/anpai" "$app/Contents/Resources/libexec/anpai"
# SwiftPM resource bundles, if any, are looked up from the app Resources directory.
for bundle in "$bin_dir"/*.bundle; do
    if [ -d "$bundle" ]; then ditto "$bundle" "$app/Contents/Resources/$(basename "$bundle")"; fi
done
codesign --force --sign "${ANPAI_SIGN_IDENTITY:--}" "$app"
codesign --verify --deep --strict "$app"
rm -rf "$output"
mv "$app" "$output"
echo "已生成 $output"
