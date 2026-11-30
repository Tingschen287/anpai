"""Owned, symlink-free alternate root for synthetic testing."""
import os
from pathlib import Path
import pwd
import stat

ROOT_ENV = 'ANPAI_TEST_TMP_ROOT'


def alternate_root(environ=None):
    env = os.environ if environ is None else environ
    if ROOT_ENV not in env:
        return None
    raw = env[ROOT_ENV]
    if not isinstance(raw, str) or not raw or '\x00' in raw:
        raise ValueError('invalid isolated test root')
    candidate = Path(raw)
    if not candidate.is_absolute() or '..' in candidate.parts:
        raise ValueError('isolated test root must be canonical')
    home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    anchor = home / 'ai' / 'tmp'
    try:
        if not home.is_absolute() or home.resolve(strict=True) != home:
            raise ValueError('account home is not canonical')
        if anchor.resolve(strict=True) != anchor:
            raise ValueError('account temporary directory contains a symlink')
        if (candidate.resolve(strict=True) != candidate or candidate == anchor
                or not candidate.is_relative_to(anchor)):
            raise ValueError('isolated test root is outside the account temporary directory')
        paths = [anchor]
        for part in candidate.relative_to(anchor).parts:
            paths.append(paths[-1] / part)
        for path in paths:
            info = path.lstat()
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)):
                raise ValueError('isolated test root has an unsafe ancestor')
    except (OSError, RuntimeError) as exc:
        raise ValueError('cannot validate isolated test root') from exc
    return candidate


def temporary_root(environ=None):
    root = alternate_root(environ)
    return root if root is not None else (Path('/private/tmp') if Path('/private/tmp').is_dir() else Path('/tmp'))


def contains_fixture(path, environ=None):
    root = temporary_root(environ).resolve(strict=True)
    try:
        path = Path(path)
        resolved = path.resolve(strict=True)
        return resolved == path and resolved != root and resolved.is_relative_to(root)
    except (OSError, RuntimeError):
        return False


def test_directory(default):
    """Preserve each caller's existing default when no override is selected."""
    root = alternate_root()
    return str(root) if root is not None else default


def isolated_fixture(path, legacy_root):
    """Preserve the existing fixture boundary unless an explicit root is selected."""
    if alternate_root() is None:
        return Path(path).is_relative_to(legacy_root)
    return contains_fixture(path)


def fixture_data(path):
    """Reject a symlinked or out-of-root data path before resolving it."""
    if alternate_root() is not None and not contains_fixture(path):
        raise ValueError('isolated fixture data directory is not canonical')
    return Path(path).resolve()


def synthetic_account_home(data):
    """Return a virtual account only for an explicitly validated synthetic data root."""
    if alternate_root() is None:
        return None
    data = Path(data)
    if not contains_fixture(data) or not data.is_dir():
        raise ValueError('synthetic account needs an isolated data directory')
    home = data / '.synthetic-account-home'
    if home.exists() or home.is_symlink():
        raise ValueError('synthetic account placeholder already exists')
    return home


def synthetic_account(data, *, triage=False):
    """Scope account-path substitution to test code; never change the policy functions."""
    from contextlib import ExitStack
    from unittest.mock import patch

    stack = ExitStack()
    home = synthetic_account_home(data)
    try:
        if home is not None:
            stack.enter_context(patch('core.backend._external.account_home', return_value=home))
            stack.enter_context(patch('core.connectors.service.account_home', return_value=home))
            if triage:
                stack.enter_context(patch('core.connectors.triage.account_home', return_value=home))
    except BaseException:
        stack.close()
        raise
    return stack


if __name__ == '__main__':
    print(temporary_root())
