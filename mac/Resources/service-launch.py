#!/usr/bin/env python3
"""Start the bundled service using the signed app's identity, without a GUI."""
import argparse
import os
from pathlib import Path
import plistlib
import re
import stat
import subprocess
import sys


def signing_arguments(app):
    """Read only a verified bundle's signing metadata; never trust the environment."""
    app = Path(app)
    subprocess.run(['/usr/bin/codesign', '--verify', '--deep', '--strict', str(app)],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    result = subprocess.run(['/usr/bin/codesign', '--display', '--verbose=4', str(app)],
                            check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    fields = {}
    for line in (result.stdout + result.stderr).splitlines():
        key, separator, value = line.partition('=')
        if separator and key in ('Identifier', 'TeamIdentifier', 'CDHash', 'Signature'):
            if key in fields:
                raise ValueError('duplicate signing field: ' + key)
            fields[key] = value
    with (app / 'Contents/Info.plist').open('rb') as stream:
        bundle_id = plistlib.load(stream).get('CFBundleIdentifier')
    if (not isinstance(bundle_id, str) or
            not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]{0,254}', bundle_id) or
            fields.get('Identifier') != bundle_id):
        raise ValueError('bundle identifier does not match the signed code')
    team = fields.get('TeamIdentifier')
    if team and team != 'not set':
        if not re.fullmatch(r'[A-Z0-9]{10}', team) or fields.get('Signature') == 'adhoc':
            raise ValueError('invalid signing team')
        return ['--signer-bundle-id', bundle_id, '--signer-team-id', team]
    cdhash = fields.get('CDHash', '')
    if fields.get('Signature') != 'adhoc' or not re.fullmatch(r'[A-Fa-f0-9]{40}', cdhash):
        raise ValueError('expected an ad-hoc signature with a cdhash')
    # The service already has a test-anchor option; the explicit prefix keeps
    # ad-hoc cdhashes distinct from existing test-certificate fingerprints.
    return ['--signer-bundle-id', bundle_id, '--signer-test-anchor', 'adhoc:' + cdhash]


def m3_arguments(path):
    if path is None:
        return []
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) |
                             getattr(os, 'O_NONBLOCK', 0))
    except OSError:
        raise ValueError('M3 配置必须是当前用户可读取的普通文件，权限正好为 0600') from None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            raise ValueError('M3 配置必须是当前用户的普通文件')
        if stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError('M3 配置文件权限必须正好为 0600')
    finally:
        os.close(descriptor)
    return ['--m3-config', str(path)]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--data-dir', required=True)
    parser.add_argument('--port', required=True)
    parser.add_argument('--fallback-port', action='store_true')
    parser.add_argument('--m3-config', type=Path)
    args = parser.parse_args()
    resources = Path(__file__).resolve().parent
    try:
        signing = signing_arguments(resources.parent.parent)
    except (OSError, ValueError, subprocess.CalledProcessError, plistlib.InvalidFileException) as exc:
        print('无法验证应用签名：' + str(exc), file=sys.stderr)
        return 1
    try:
        m3 = m3_arguments(args.m3_config)
    except (OSError, ValueError) as exc:
        print('无法加载 M3 配置：' + str(exc), file=sys.stderr)
        return 1
    for key in ('ANPAI_SIGNER_BUNDLE_ID', 'ANPAI_SIGNER_TEAM_ID', 'ANPAI_SIGNER_TEST_ANCHOR'):
        os.environ.pop(key, None)
    os.chdir(resources)
    fallback = ['--fallback-port'] if args.fallback_port else []
    os.execv(sys.executable, [sys.executable, '-m', 'core.api', '--data-dir', args.data_dir,
                              '--port', args.port, *fallback, *m3, *signing])


if __name__ == '__main__':
    sys.exit(main())
