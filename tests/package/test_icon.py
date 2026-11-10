"""Icon asset checks that never start the App or its window."""
import os
from pathlib import Path
import plistlib
import struct
import subprocess
import tempfile
import unittest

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


class IconAssetTests(unittest.TestCase):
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
