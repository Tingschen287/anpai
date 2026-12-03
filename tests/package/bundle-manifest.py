"""Verify a delivered app and emit its manifest with the acceptance-18 fingerprint."""
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import stat
import subprocess
import sys


def digest(data):
    return hashlib.sha256(data).hexdigest()


def manifest(root):
    result = {}

    def visit(directory):
        for path in sorted(directory.iterdir()):
            relative = path.relative_to(root).as_posix()
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode):
                value = ('link', os.readlink(path))
                if not path.resolve(strict=True).is_relative_to(root):
                    raise ValueError(f'bundle link leaves the app: {relative}')
            elif stat.S_ISDIR(mode):
                value = ('dir', None)
                visit(path)
            elif stat.S_ISREG(mode):
                value = ('file', digest(path.read_bytes()))
            else:
                raise ValueError(f'unsupported bundle file: {relative}')
            result[relative] = (value[0], stat.S_IMODE(mode), value[1])

    visit(root)
    return result


def main():
    app = Path(sys.argv[1]).resolve(strict=True)
    with (app / 'Contents/Info.plist').open('rb') as stream:
        executable = plistlib.load(stream)['CFBundleExecutable']
    if executable != Path(executable).name:
        raise ValueError('invalid bundle executable name')
    mode = (app / 'Contents/MacOS' / executable).lstat().st_mode
    if not stat.S_ISREG(mode) or not mode & 0o111:
        raise ValueError('bundle executable must be an executable regular file')
    codesign = ['/usr/bin/codesign']
    subprocess.run([*codesign, '--verify', '--deep', '--strict', app], check=True)
    display = subprocess.run([*codesign, '--display', '--verbose=4', app],
                             check=True, capture_output=True, text=True)
    cdhash = re.search(r'(?m)^CDHash=([0-9a-fA-F]{40})$', display.stderr)
    if cdhash is None:
        raise ValueError('codesign did not report a CDHash')
    entries = manifest(app)
    print(json.dumps({'sha256': digest(json.dumps(entries, sort_keys=True).encode()),
                      'CDHash': cdhash[1], 'files': entries}, sort_keys=True, indent=2))


if __name__ == '__main__':
    main()
