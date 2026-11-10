#!/usr/bin/env python3
"""生成 mac/Resources/AppIcon.icns（一次性开发工具，构建 App 不跑它）。

图标源是 owner 选定的 A4「横梁接光标」，在
`1.design/brand/agent-deck-logo/`：README 与 make_logo.py 写了几何与出图方式。
那个目录已有 16–512 的 PNG（make_logo.py 按几何直接画），缺 1024；这里用同一个
`png()` 从几何渲染 1024，不从 512 拉伸。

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
# 源目录现成的 PNG；同一像素只出一张，按尺寸复用
SHIPPED = {16: 'app-icon-16.png', 32: 'app-icon-32.png', 64: 'app-icon-64.png',
           128: 'app-icon-128.png', 256: 'app-icon-256.png', 512: 'app-icon-512.png'}


def load_logo(source: Path):
    path = source / 'make_logo.py'
    spec = importlib.util.spec_from_file_location('make_logo', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def build_iconset(source: Path, iconset: Path) -> None:
    logo = load_logo(source)
    iconset.mkdir(parents=True, exist_ok=True)
    for name, _, pixels in ENTRIES:
        target = iconset / name
        if pixels == 1024:
            logo.png(1024, logo.LIME, logo.INK).save(target)
        else:
            target.write_bytes((source / 'png' / SHIPPED[pixels]).read_bytes())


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
                        help='agent-deck-logo 目录（含 make_logo.py 与 png/）')
    parser.add_argument('--out', type=Path, default=Path(__file__).with_name('AppIcon.icns'))
    parser.add_argument('--verify', action='store_true', help='用 iconutil 解开并核对尺寸')
    args = parser.parse_args(argv)
    source = args.source.expanduser().resolve()
    args.out = args.out.expanduser().resolve()
    with tempfile.TemporaryDirectory(prefix='anpai-icon-') as tmp:
        iconset = Path(tmp) / 'AppIcon.iconset'
        build_iconset(source, iconset)
        pack(iconset, args.out)
    print(f'已生成 {args.out}（{args.out.stat().st_size} 字节）')
    if args.verify:
        verify(args.out)
    return 0


if __name__ == '__main__':
    sys.exit(main())
