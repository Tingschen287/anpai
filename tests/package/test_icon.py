"""Icon asset checks that never start the App or its window."""
import os
from pathlib import Path
import plistlib
import struct
import subprocess
import tempfile
import unittest
import zlib

ROOT = Path(__file__).resolve().parents[2]
RESOURCES = ROOT / 'mac/Resources'
ICON_NAME = 'AppIcon'
# iconset 文件名 → 像素；iconutil 解出来的 512@2x 必须是真 1024，不能是拉伸图
EXPECTED = {
    'icon_16x16.png': 16, 'icon_16x16@2x.png': 32, 'icon_32x32.png': 32,
    'icon_32x32@2x.png': 64, 'icon_128x128.png': 128, 'icon_128x128@2x.png': 256,
    'icon_256x256.png': 256, 'icon_256x256@2x.png': 512, 'icon_512x512.png': 512,
    'icon_512x512@2x.png': 1024,
}


def png_size(path):
    header = path.read_bytes()[:24]
    if header[:8] != b'\x89PNG\r\n\x1a\n':
        raise AssertionError(f'{path} 不是 PNG')
    return struct.unpack('>II', header[16:24])


def unpack(icns, destination):
    """iconutil 是系统工具，不需要额外安装；只做解码，不触碰图形界面。"""
    subprocess.run(['/usr/bin/iconutil', '--convert', 'iconset', str(icns),
                    '-o', str(destination)], check=True, capture_output=True)
    return destination


def embedded_png(icns, ostype):
    """直接读取 ICNS 的 PNG 条目，像素测试也能在 Linux CI 跑。"""
    data = icns.read_bytes()
    if data[:4] != b'icns' or struct.unpack('>I', data[4:8])[0] != len(data):
        raise AssertionError('invalid ICNS container')
    offset = 8
    while offset < len(data):
        kind, length = struct.unpack('>4sI', data[offset:offset + 8])
        if length < 8 or offset + length > len(data):
            raise AssertionError('invalid ICNS entry')
        if kind == ostype:
            return data[offset + 8:offset + length]
        offset += length
    raise AssertionError(f'missing {ostype!r}')


def rgba_pixels(png):
    """标准库解开本资产的 8-bit RGBA PNG，支持 PNG 全部五种行过滤。"""
    if png[:8] != b'\x89PNG\r\n\x1a\n':
        raise AssertionError('invalid PNG')
    width, height, depth, color, compression, filtering, interlace = struct.unpack(
        '>IIBBBBB', png[16:29])
    if (depth, color, compression, filtering, interlace) != (8, 6, 0, 0, 0):
        raise AssertionError('expected non-interlaced 8-bit RGBA')
    offset, compressed = 8, bytearray()
    while offset < len(png):
        length = struct.unpack('>I', png[offset:offset + 4])[0]
        if png[offset + 4:offset + 8] == b'IDAT':
            compressed.extend(png[offset + 8:offset + 8 + length])
        offset += length + 12
    raw = zlib.decompress(compressed)
    stride = width * 4
    if len(raw) != (stride + 1) * height:
        raise AssertionError('invalid PNG scanline length')
    previous, output = bytearray(stride), bytearray()
    for start in range(0, len(raw), stride + 1):
        kind = raw[start]
        row = bytearray(raw[start + 1:start + 1 + stride])
        if kind not in range(5):
            raise AssertionError('invalid PNG filter')
        for i in range(stride) if kind else ():
            left = row[i - 4] if i >= 4 else 0
            above, upper_left = previous[i], previous[i - 4] if i >= 4 else 0
            if kind == 1:
                predictor = left
            elif kind == 2:
                predictor = above
            elif kind == 3:
                predictor = (left + above) // 2
            else:
                p = left + above - upper_left
                predictor = min((left, above, upper_left), key=lambda v: abs(p - v))
            row[i] = (row[i] + predictor) & 255
        output.extend(row)
        previous = row
    return width, height, output


class IconAssetTests(unittest.TestCase):
    def test_1024_has_transparent_margins_white_tile_and_black_logo(self):
        width, height, pixels = rgba_pixels(embedded_png(RESOURCES / 'AppIcon.icns', b'ic10'))
        self.assertEqual((width, height), (1024, 1024))

        def pixel(x, y):
            offset = (y * width + x) * 4
            return tuple(pixels[offset:offset + 4])

        # 完整的四边 100px 留白，不只抽查四个角。
        for y in range(height):
            alpha = pixels[(y * width) * 4 + 3:((y + 1) * width) * 4:4]
            if y < 100 or y >= 924:
                self.assertFalse(any(alpha), f'opaque margin at y={y}')
            else:
                self.assertFalse(any(alpha[:100]) or any(alpha[924:]), f'opaque margin at y={y}')
        for x, y in ((100, 100), (923, 100), (100, 923), (923, 923)):
            self.assertEqual(pixel(x, y)[3], 0, (x, y))
        for x, y in ((512, 300), (550, 610), (200, 512), (823, 512)):
            self.assertEqual(pixel(x, y), (255, 255, 255, 255), (x, y))
        for x, y in ((512, 100), (512, 923), (100, 512), (923, 512)):
            self.assertEqual(pixel(x, y)[:3], (255, 255, 255), (x, y))
            self.assertGreater(pixel(x, y)[3], 0, (x, y))
        colors = set(zip(pixels[0::4], pixels[1::4], pixels[2::4], pixels[3::4]))
        self.assertIn((0, 0, 0, 255), colors)
        self.assertTrue(any(0 < a < 255 for _, _, _, a in colors), 'missing antialiasing')
        self.assertNotIn((180, 245, 70, 255), colors)  # 原来的 #b4f546
        self.assertTrue(all(r == g == b for r, g, b, a in colors if a), 'unexpected colored pixels')
        black_x = [i % width for i in range(width * height)
                   if pixels[i * 4:i * 4 + 4] == b'\0\0\0\xff']
        self.assertTrue(0.55 <= (max(black_x) - min(black_x) + 1) / 824 <= 0.65)

    @unittest.skipUnless(os.path.exists('/usr/bin/iconutil'), 'iconutil is macOS only; Linux CI skips the decode')
    def test_bundle_icon_file_is_a_real_iconset_with_1024(self):
        icns = RESOURCES / (ICON_NAME + '.icns')
        self.assertTrue(icns.is_file(), icns)
        with tempfile.TemporaryDirectory(prefix='anpai-icon-test-') as tmp:
            iconset = unpack(icns, Path(tmp) / 'AppIcon.iconset')
            self.assertEqual(sorted(p.name for p in iconset.iterdir()), sorted(EXPECTED))
            for name, pixels in EXPECTED.items():
                with self.subTest(name=name):
                    self.assertEqual(png_size(iconset / name), (pixels, pixels))

    def test_info_plist_points_at_the_committed_icon(self):
        with (RESOURCES / 'Info.plist').open('rb') as stream:
            info = plistlib.load(stream)
        self.assertEqual(info['CFBundleIconFile'], ICON_NAME)
        self.assertTrue((RESOURCES / (info['CFBundleIconFile'] + '.icns')).is_file())


@unittest.skipUnless(os.environ.get('ANPAI_PACKAGE_TEST_APP'),
                     'run tests/package/check-app.sh with a built .app')
class BundleIconTests(unittest.TestCase):
    def setUp(self):
        self.app = Path(os.environ['ANPAI_PACKAGE_TEST_APP'])
        self.resources = self.app / 'Contents/Resources'
        with (self.app / 'Contents/Info.plist').open('rb') as stream:
            self.info = plistlib.load(stream)
        self.tmp = tempfile.TemporaryDirectory(prefix='anpai-icon-bundle-')
        self.addCleanup(self.tmp.cleanup)

    def test_delivered_bundle_carries_the_same_icon(self):
        name = self.info['CFBundleIconFile']
        self.assertEqual(name, ICON_NAME)
        delivered = self.resources / (name + '.icns')
        self.assertTrue(delivered.is_file(), delivered)
        self.assertEqual(delivered.read_bytes(), (RESOURCES / (name + '.icns')).read_bytes())
        iconset = unpack(delivered, Path(self.tmp.name) / 'out.iconset')
        self.assertEqual(png_size(iconset / 'icon_512x512@2x.png'), (1024, 1024))

    def test_icon_is_inside_the_signed_bundle(self):
        subprocess.run(['/usr/bin/codesign', '--verify', '--deep', '--strict', str(self.app)],
                       check=True, capture_output=True)


if __name__ == '__main__':
    unittest.main()
