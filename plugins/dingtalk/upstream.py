import json
import os
from pathlib import Path
import stat


MAX_CREDENTIAL_BYTES = 64 * 1024


def load_credentials(path):
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) |
                             getattr(os, 'O_NONBLOCK', 0))
    except OSError:
        raise ValueError('钉钉凭据必须是当前用户可读取的普通文件，拒绝启动') from None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            raise ValueError('钉钉凭据必须是当前用户的普通文件，拒绝启动')
        if stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError('钉钉凭据文件权限必须正好为 0600，拒绝启动')
        if info.st_size > MAX_CREDENTIAL_BYTES:
            raise ValueError('钉钉凭据文件过大，拒绝启动')
        try:
            with os.fdopen(descriptor, 'r', encoding='utf-8') as stream:
                descriptor = None
                text = stream.read(MAX_CREDENTIAL_BYTES + 1)
            credentials = json.loads(text)
        except (OSError, UnicodeError, json.JSONDecodeError):
            raise ValueError('钉钉凭据必须是可读取的有效 UTF-8 JSON 对象，拒绝启动') from None
    finally:
        if descriptor is not None:
            os.close(descriptor)
    if not isinstance(credentials, dict) or not credentials or any(
            not isinstance(key, str) or not key or not isinstance(value, str) or not value
            for key, value in credentials.items()):
        raise ValueError('钉钉凭据必须是非空字符串组成的 JSON 对象，拒绝启动')
    return credentials


class OfflineUpstream:
    def __init__(self, path, offset=0):
        self.path = path
        self.offset = offset
        self.file = None
        if path != "-":
            self.file = open(path, "rb")
            if offset > os.fstat(self.file.fileno()).st_size:
                raise ValueError("cursor exceeds synthetic input")
            self.file.seek(offset)

    def read(self):
        if self.file is None:
            return None
        start = self.file.tell()
        if start != self.offset:
            raise ValueError("invalid synthetic cursor")
        if start > os.fstat(self.file.fileno()).st_size:
            raise ValueError("cursor exceeds synthetic input")
        line = self.file.readline()
        if not line:
            return None
        if not line.endswith(b"\n"):
            self.file.seek(start)
            return None
        try:
            record = json.loads(line.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError):
            raise ValueError("invalid synthetic input") from None
        if not isinstance(record, dict):
            raise ValueError("invalid synthetic input")
        return record, self.file.tell()

    def close(self):
        if self.file is not None:
            self.file.close()


class RealUpstream:
    def __init__(self, credentials_path=None):
        self.credentials = load_credentials(credentials_path or Path(__file__).with_name('credentials.json'))
        raise RuntimeError("真实钉钉上游尚未接入，拒绝启动")
