"""Read-only workspace checks on a directory opened without following links."""
from collections import deque
from contextlib import contextmanager
import errno
import hashlib
import json
import os
from pathlib import Path
import stat

from health_rules import inspect_rules


DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


@contextmanager
def opened(path, flags, dir_fd=None):
    fd = os.open(path, flags, dir_fd=dir_fd)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def directory(root_fd, parts):
    # Holding ancestor descriptors and using O_NOFOLLOW at every step also
    # protects reads when a directory is replaced between scan and open.
    fd = os.dup(root_fd)
    try:
        for part in parts:
            next_fd = os.open(part, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        yield fd
    finally:
        os.close(fd)


class WorkspaceFiles:
    def __init__(self, root, root_fd):
        self.root = root
        self.fd = root_fd
        self.entries = {}
        self.links = {}
        self._scan(root_fd, ())

    def _scan(self, fd, prefix):
        with os.scandir(fd) as directory_entries:
            names = sorted(entry.name for entry in directory_entries)
        for name in names:
            relative = (*prefix, name)
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            self.entries[relative] = info
            if stat.S_ISLNK(info.st_mode):
                self.links[relative] = os.readlink(name, dir_fd=fd)
            elif stat.S_ISDIR(info.st_mode):
                with opened(name, DIR_FLAGS, fd) as child:
                    self._scan(child, relative)

    def _resolve(self, parts):
        """Resolve names against the scanned entries, with no target I/O."""
        resolved = ()
        pending = deque(parts)
        hops = 0
        while pending:
            part = pending.popleft()
            if part in ("", "."):
                continue
            if part == "..":
                if not resolved:
                    return (), "symlink_escape"
                resolved = resolved[:-1]
                continue
            current = (*resolved, part)
            info = self.entries.get(current)
            if info is None:
                return (), "symlink_broken"
            if current in self.links:
                hops += 1
                if hops > 40:
                    return (), "symlink_broken"
                target = self.links[current]
                if target.startswith("/"):
                    anchor = str(self.root)
                    if target == anchor:
                        target = ""
                    elif target.startswith(anchor.rstrip("/") + "/"):
                        target = target[len(anchor.rstrip("/")) + 1:]
                    else:
                        return (), "symlink_escape"
                    resolved = ()
                pending.extendleft(reversed(target.split("/")))
            elif pending and not stat.S_ISDIR(info.st_mode):
                return (), "symlink_broken"
            else:
                resolved = current
        return resolved, None

    def link_issues(self):
        for path in self.links:
            _, error = self._resolve(path)
            if error:
                yield error, path

    def path_blocked(self, parts):
        # A broken or escaping link is already reported at the link itself.
        for end in range(1, len(parts) + 1):
            prefix = parts[:end]
            if prefix in self.links:
                return self._resolve(prefix)[1] is not None
        return False

    def exists(self, parts):
        return self._resolve(parts)[1] is None

    def read(self, parts, limit):
        path, error = self._resolve(parts)
        if error or not path or not stat.S_ISREG(self.entries[path].st_mode):
            raise ValueError("workspace source unavailable")
        with directory(self.fd, path[:-1]) as parent, opened(path[-1], FILE_FLAGS, parent) as fd:
            info = os.fstat(fd)
            expected = self.entries[path]
            if (not stat.S_ISREG(info.st_mode) or info.st_size > limit
                    or (info.st_dev, info.st_ino) != (expected.st_dev, expected.st_ino)):
                raise ValueError("workspace source changed or too large")
            with os.fdopen(fd, "rb", closefd=False) as stream:
                data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError("workspace source too large")
        return data


def check(path):
    if not isinstance(path, str) or not os.path.isabs(path) or "\0" in path:
        raise ValueError("workspace path must be absolute")
    if ".." in path.split("/"):
        raise ValueError("workspace path may not include '..'")
    root = Path("/" + path.lstrip("/"))
    try:
        with opened("/", DIR_FLAGS) as base, directory(base, root.parts[1:]) as fd:
            files = WorkspaceFiles(root, fd)
            findings = set(files.link_issues())
            findings.update(inspect_rules(files))
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EMLINK):
            raise NotADirectoryError(str(root)) from None
        raise
    issues = [{"code": code, "path": "/".join(relative)} for code, relative in
              sorted(findings, key=lambda issue: (issue[1], issue[0]))]
    workspace_id = hashlib.sha256(json.dumps(str(root), ensure_ascii=False).encode()).hexdigest()[:24]
    return {"id": "workspace:" + workspace_id, "passed": not issues, "issues": issues}
