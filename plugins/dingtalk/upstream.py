import json
import os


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
    def __init__(self):
        raise RuntimeError("M3 安全评审前不接真实事件")
