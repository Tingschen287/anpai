#!/usr/bin/env python3
"""生成 mac/Resources/AppIcon.icns（一次性开发工具，构建 App 不跑它）。

图标源是 owner 选定的 A4「横梁接光标」，在
`1.design/brand/agent-deck-logo/`：README 与 make_logo.py 写了几何与出图方式。
只读取 make_logo.py 的 A4 几何；所有尺寸独立按 8 倍采样渲染，不复用旧配色 PNG。
1024 画布：824 白色底板、四周 100 透明留边、185 连续圆角、60% 宽纯黑 logo。
圆角使用指数 2.5 的局部超椭圆，与直边平滑相接；不加投影。

本机 `iconutil --convert icns` 不可用（连 Apple 自己的 iconset 也报
"Invalid Iconset"），所以 iconset → icns 由本脚本按 ICNS 容器格式写 PNG 条目；
解码仍交给 `iconutil --convert iconset` 校验。

用法：
  /usr/bin/python3 mac/Resources/make-appicon.py --source <agent-deck-logo 目录> --verify
需要 Pillow（系统 /usr/bin/python3 自带）。
"""
from __future__ import annotations

import argparse
import importlib.util
import math
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

# iconset 文件名 → (OSType, 像素)
ENTRIES = (
    ('icon_16x16.png', 'icp4', 16),
    ('icon_16x16@2x.png', 'ic11', 32),
    ('icon_32x32.png', 'icp5', 32),
    ('icon_32x32@2x.png', 'ic12', 64),
    ('icon_128x128.png', 'ic07', 128),
    ('icon_128x128@2x.png', 'ic13', 256),
    ('icon_256x256.png', 'ic08', 256),
    ('icon_256x256@2x.png', 'ic14', 512),
    ('icon_512x512.png', 'ic09', 512),
    ('icon_512x512@2x.png', 'ic10', 1024),
)
# 所有尺寸共用的设计坐标（1024 画布），没有阴影。
CANVAS = 1024
TILE_SIZE = 824
TILE_INSET = (CANVAS - TILE_SIZE) / 2
CORNER_RADIUS = 185
CORNER_EXPONENT = 2.5
LOGO_WIDTH_RATIO = 0.60
BACKGROUND = (255, 255, 255, 255)
FOREGROUND = (0, 0, 0, 255)
SUPERSAMPLING = 8


def load_logo(source: Path):
    path = source / 'make_logo.py'
    spec = importlib.util.spec_from_file_location('make_logo', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def render_icon(logo, pixels: int):
    """从源几何直接画此像素尺寸；最后仅缩小本尺寸的抗锯齿采样。"""
    from PIL import Image, ImageDraw

    side = pixels * SUPERSAMPLING
    scale = side / CANVAS
    image = Image.new('RGBA', (side, side), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    low, high = TILE_INSET, CANVAS - TILE_INSET
    radius = CORNER_RADIUS
    outline = []
    # 每角 256 段；超椭圆在接直边处曲率趋于零，避免普通圆弧的突变。
    for cx, cy, start in ((high - radius, low + radius, -90),
                          (high - radius, high - radius, 0),
                          (low + radius, high - radius, 90),
                          (low + radius, low + radius, 180)):
        for step in range(257):
            angle = math.radians(start + 90 * step / 256)
            cosine, sine = math.cos(angle), math.sin(angle)
            x = cx + radius * math.copysign(abs(cosine) ** (2 / CORNER_EXPONENT), cosine)
            y = cy + radius * math.copysign(abs(sine) ** (2 / CORNER_EXPONENT), sine)
            outline.append((x * scale, y * scale))
    draw.polygon(outline, fill=BACKGROUND)

    # A4 的实际边界 x=5..43、y=8..40；按边界居中，保持原比例和光标挖空。
    unit = TILE_SIZE * LOGO_WIDTH_RATIO / 38

    def point(x, y):
        return ((CANVAS / 2 + (x - 24) * unit) * scale,
                (CANVAS / 2 + (y - 24) * unit) * scale)

    def rectangle(bounds, fill):
        x0, y0, x1, y1 = bounds
        draw.rectangle([point(x0, y0), point(x1, y1)], fill=fill)

    draw.polygon([point(x, y) for x, y in logo.LEG], fill=FOREGROUND)
    rectangle(logo.BAR, FOREGROUND)
    rectangle(logo.STEM, FOREGROUND)
    cx, cy, radius = logo.BOWL
    draw.pieslice([point(cx - radius, cy - radius), point(cx + radius, cy + radius)],
                  start=-90, end=90, fill=FOREGROUND)
    rectangle(logo.HOLE, BACKGROUND)
    image = image.resize((pixels, pixels), Image.Resampling.LANCZOS)
    # Lanczos 在轮廓外有微小振铃；透明留边不允许出现这些半透明像素。
    inset = math.floor(TILE_INSET * pixels / CANVAS)
    clipped = Image.new('RGBA', image.size, (0, 0, 0, 0))
    clipped.paste(image.crop((inset, inset, pixels - inset, pixels - inset)), (inset, inset))
    return clipped


def build_iconset(source: Path, iconset: Path, preview_dir: Path | None = None) -> None:
    logo = load_logo(source)
    iconset.mkdir(parents=True, exist_ok=True)
    rendered = {}
    for name, _, pixels in ENTRIES:
        target = iconset / name
        if pixels not in rendered:
            rendered[pixels] = render_icon(logo, pixels)
        rendered[pixels].save(target)
    if preview_dir is not None:
        preview_dir.mkdir(parents=True, exist_ok=True)
        for pixels in (1024, 128):
            rendered[pixels].save(preview_dir / f'app-icon-{pixels}.png')


def pack(iconset: Path, out: Path) -> None:
    body = b''
    for name, ostype, _ in ENTRIES:
        data = (iconset / name).read_bytes()
        body += ostype.encode('ascii') + struct.pack('>I', len(data) + 8) + data
    out.write_bytes(b'icns' + struct.pack('>I', len(body) + 8) + body)


def verify(icns: Path) -> None:
    from PIL import Image

    with tempfile.TemporaryDirectory(prefix='anpai-icon-verify-') as tmp:
        subprocess.run(['/usr/bin/iconutil', '--convert', 'iconset', str(icns),
                        '-o', str(Path(tmp) / 'out.iconset')], check=True)
        decoded = Path(tmp) / 'out.iconset'
        for name, _, pixels in ENTRIES:
            with Image.open(decoded / name) as image:
                if image.size != (pixels, pixels):
                    raise SystemExit(f'{name}: {image.size}，应为 {pixels}')
    print('verify: ok，含 ' + '、'.join(str(p) for p in sorted({p for _, _, p in ENTRIES})))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--source', required=True, type=Path,
                        help='agent-deck-logo 目录（含 make_logo.py）')
    parser.add_argument('--out', type=Path, default=Path(__file__).with_name('AppIcon.icns'))
    parser.add_argument('--verify', action='store_true', help='用 iconutil 解开并核对尺寸')
    parser.add_argument('--preview-dir', type=Path, help='另存 1024 和 128 PNG 的目录')
    args = parser.parse_args(argv)
    source = args.source.expanduser().resolve()
    args.out = args.out.expanduser().resolve()
    with tempfile.TemporaryDirectory(prefix='anpai-icon-') as tmp:
        iconset = Path(tmp) / 'AppIcon.iconset'
        build_iconset(source, iconset, args.preview_dir)
        pack(iconset, args.out)
    print(f'已生成 {args.out}（{args.out.stat().st_size} 字节）')
    if args.verify:
        verify(args.out)
    return 0


if __name__ == '__main__':
    sys.exit(main())
