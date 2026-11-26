"""Verify Graph submission manifests and project files without following links."""

import errno
import hashlib
import hmac
import json
import os
import re
import stat


MANIFEST_MAX_BYTES = 8 * 1024 * 1024
HEAD_MAX_BYTES = 64 * 1024
EVIDENCE_MAX_BYTES = 50 * 1024 * 1024
DIRECTORY_MAX_BYTES = 200 * 1024 * 1024
DIRECTORY_MAX_FILES = 10_000
DIRECTORY_MAX_ENTRIES = 20_000
DIRECTORY_MAX_DEPTH = 128
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_DIRECTORY_FLAGS = (
    getattr(os, "O_PATH", 0) or getattr(os, "O_SEARCH", 0) or os.O_RDONLY
) | os.O_DIRECTORY | os.O_NOFOLLOW


class GraphReadError(Exception):
    """A stable, non-sensitive error code for the Graph read API."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _digest_is_valid(value):
    return isinstance(value, str) and _SHA256.fullmatch(value) is not None


def _parts(relative):
    if (not isinstance(relative, str) or not relative or relative.startswith("/")
            or "\\" in relative or "\x00" in relative):
        raise GraphReadError("EVIDENCE_OUTSIDE_PROJECT")
    parts = relative.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise GraphReadError("EVIDENCE_OUTSIDE_PROJECT")
    return parts


def _translate_open_error(exc):
    if exc.errno == errno.ENOENT:
        return GraphReadError("EVIDENCE_NOT_FOUND")
    if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.EMLINK):
        return GraphReadError("EVIDENCE_OUTSIDE_PROJECT")
    return GraphReadError("EVIDENCE_CHANGED")


def open_project_root(root):
    """Open the bound directory component by component without following links."""
    try:
        root = os.fspath(root)
    except TypeError as exc:
        raise GraphReadError("EVIDENCE_OUTSIDE_PROJECT") from exc
    if (not isinstance(root, str) or not root.startswith("/") or "\x00" in root
            or any(part in (".", "..") for part in root.split("/"))):
        raise GraphReadError("EVIDENCE_OUTSIDE_PROJECT")
    descriptor = os.open("/", _DIRECTORY_FLAGS)
    try:
        for part in filter(None, root.split("/")):
            next_descriptor = os.open(part, _DIRECTORY_FLAGS, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = next_descriptor
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def _open_target(root, relative, *, directory=False):
    """Open each component from / with openat; no component may be a symlink."""
    parts = _parts(relative)
    descriptor = None
    try:
        descriptor = open_project_root(root)
        for part in parts[:-1]:
            next_descriptor = os.open(part, _DIRECTORY_FLAGS, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = next_descriptor
        flags = (_DIRECTORY_FLAGS if directory else os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        target = os.open(parts[-1], flags, dir_fd=descriptor)
    except OSError as exc:
        raise _translate_open_error(exc) from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)
    try:
        info = os.fstat(target)
        if not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)):
            raise GraphReadError("EVIDENCE_CHANGED")
        if not directory and info.st_nlink != 1:
            raise GraphReadError("EVIDENCE_OUTSIDE_PROJECT")
    except BaseException:
        os.close(target)
        raise
    return target


def _file_state(descriptor):
    info = os.fstat(descriptor)
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
            info.st_ctime_ns, info.st_nlink)


def _read_descriptor(descriptor, limit, *, digest_only=False):
    try:
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode):
                raise GraphReadError("EVIDENCE_CHANGED")
            if info.st_nlink != 1:
                raise GraphReadError("EVIDENCE_OUTSIDE_PROJECT")
        except BaseException:
            os.close(descriptor)
            raise
        with os.fdopen(descriptor, "rb") as handle:
            before = _file_state(handle.fileno())
            if before[2] > limit:
                raise GraphReadError("EVIDENCE_CHANGED")
            digest = hashlib.sha256()
            chunks = []
            total = 0
            while True:
                chunk = handle.read(min(1024 * 1024, limit + 1 - total))
                if not chunk:
                    break
                total += len(chunk)
                if total > limit:
                    raise GraphReadError("EVIDENCE_CHANGED")
                digest.update(chunk)
                if not digest_only:
                    chunks.append(chunk)
            if _file_state(handle.fileno()) != before or total != before[2]:
                raise GraphReadError("EVIDENCE_CHANGED")
    except OSError as exc:
        raise GraphReadError("EVIDENCE_CHANGED") from exc
    return digest.hexdigest() if digest_only else b"".join(chunks)


def _read(root, relative, limit, *, digest_only=False):
    descriptor = _open_target(root, relative)
    try:
        before = _file_state(descriptor)
    except BaseException:
        os.close(descriptor)
        raise
    result = _read_descriptor(descriptor, limit, digest_only=digest_only)
    current = _open_target(root, relative)
    try:
        if _file_state(current) != before:
            raise GraphReadError("EVIDENCE_CHANGED")
    finally:
        os.close(current)
    return result


def _unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate JSON object key")
        value[key] = item
    return value


def _hashed_record(root, relative, field, limit):
    raw = _read(root, relative, limit)
    try:
        manifest = json.loads(raw, object_pairs_hook=_unique_object,
                              parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        if not isinstance(manifest, dict):
            raise ValueError("manifest is not an object")
        embedded = manifest.get(field)
        without_hash = dict(manifest)
        without_hash.pop(field, None)
        canonical = json.dumps(without_hash, ensure_ascii=False, sort_keys=True,
                               separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (ValueError, UnicodeError, TypeError, OverflowError, RecursionError) as exc:
        raise GraphReadError("EVIDENCE_CHANGED") from exc
    actual = hashlib.sha256(canonical).hexdigest()
    if not _digest_is_valid(embedded) or not hmac.compare_digest(actual, embedded):
        raise GraphReadError("EVIDENCE_CHANGED")
    return manifest, actual


def load_manifest(root, relative, expected_hash, project, node, attempt):
    """Verify an event-bound manifest and return its contents to the caller.

    expected_hash must be obtained from a verified submission event, never from
    the manifest or a client. This function does not establish event provenance.
    """
    if (not _digest_is_valid(expected_hash) or not isinstance(project, str)
            or not isinstance(node, str) or type(attempt) is not int or attempt < 1):
        raise GraphReadError("GRAPH_BINDING_MISMATCH")
    manifest, actual = _hashed_record(root, relative, "manifest_sha256", MANIFEST_MAX_BYTES)
    if not hmac.compare_digest(actual, expected_hash):
        raise GraphReadError("EVIDENCE_CHANGED")
    if (manifest.get("project_id") != project or manifest.get("node_id") != node
            or type(manifest.get("attempt")) is not int or manifest["attempt"] != attempt):
        raise GraphReadError("GRAPH_BINDING_MISMATCH")
    return manifest


def verify_head(root, relative, project, latest_event):
    """Bind the controller's independently sealed head to its projected tail event."""
    if (not isinstance(project, str) or not project or not isinstance(latest_event, dict)
            or latest_event.get("schema_version") != "1.0"
            or latest_event.get("project_id") != project
            or type(latest_event.get("seq")) is not int or latest_event["seq"] < 1
            or not isinstance(latest_event.get("event_id"), str) or not latest_event["event_id"]
            or not _digest_is_valid(latest_event.get("event_sha256"))):
        raise GraphReadError("GRAPH_BINDING_MISMATCH")
    try:
        head, actual = _hashed_record(root, relative, "head_sha256", HEAD_MAX_BYTES)
    except GraphReadError as exc:
        if exc.code == "EVIDENCE_NOT_FOUND":
            raise GraphReadError("GRAPH_BINDING_MISMATCH") from exc
        raise
    fields = ("schema_version", "project_id", "seq", "event_id", "event_sha256")
    if (type(head.get("seq")) is not int
            or any(head.get(field) != latest_event.get(field) for field in fields)):
        raise GraphReadError("GRAPH_BINDING_MISMATCH")
    return actual


def verify_file(root, relative, expected_hash):
    """Safely hash a regular project file and compare with a manifest digest."""
    if not _digest_is_valid(expected_hash):
        raise GraphReadError("GRAPH_BINDING_MISMATCH")
    actual = _read(root, relative, EVIDENCE_MAX_BYTES, digest_only=True)
    if not hmac.compare_digest(actual, expected_hash):
        raise GraphReadError("EVIDENCE_CHANGED")
    return actual


def verify_directory(root, relative, expected_hash):
    """Verify the controller's canonical directory digest without following links."""
    if not _digest_is_valid(expected_hash):
        raise GraphReadError("GRAPH_BINDING_MISMATCH")
    entries = []
    file_states = {}
    directory_states = {}
    children = {}
    total_size = 0
    seen = 0
    # listdir requires a readable directory rather than Linux O_PATH.
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

    def walk(directory_fd, prefix, depth):
        nonlocal total_size, seen
        if depth > DIRECTORY_MAX_DEPTH:
            raise GraphReadError("EVIDENCE_CHANGED")
        before = _file_state(directory_fd)
        children[prefix] = set()
        try:
            with os.scandir(directory_fd) as listing:
                for entry in listing:
                    name = entry.name
                    seen += 1
                    if seen > DIRECTORY_MAX_ENTRIES:
                        raise GraphReadError("EVIDENCE_CHANGED")
                    _parts(name)
                    info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                    path = (*prefix, name)
                    children[prefix].add(path)
                    if stat.S_ISLNK(info.st_mode):
                        raise GraphReadError("EVIDENCE_OUTSIDE_PROJECT")
                    if stat.S_ISDIR(info.st_mode):
                        child = os.open(name, directory_flags, dir_fd=directory_fd)
                        try:
                            walk(child, path, depth + 1)
                        finally:
                            os.close(child)
                    elif stat.S_ISREG(info.st_mode):
                        if len(entries) >= DIRECTORY_MAX_FILES:
                            raise GraphReadError("EVIDENCE_CHANGED")
                        child = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                                        dir_fd=directory_fd)
                        try:
                            file_state = _file_state(child)
                            size = file_state[2]
                        except BaseException:
                            os.close(child)
                            raise
                        total_size += size
                        if total_size > DIRECTORY_MAX_BYTES:
                            os.close(child)
                            raise GraphReadError("EVIDENCE_CHANGED")
                        digest = _read_descriptor(child, EVIDENCE_MAX_BYTES, digest_only=True)
                        file_states[path] = file_state
                        entries.append({"path": "/".join(path), "sha256": digest, "size_bytes": size})
                    else:
                        raise GraphReadError("EVIDENCE_CHANGED")
            if _file_state(directory_fd) != before:
                raise GraphReadError("EVIDENCE_CHANGED")
            directory_states[prefix] = before
        except OSError as exc:
            raise _translate_open_error(exc) from exc

    def recheck(directory_fd, prefix):
        """Detect changes to files or nested directories after their first read."""
        expected = directory_states[prefix]
        if _file_state(directory_fd) != expected:
            raise GraphReadError("EVIDENCE_CHANGED")
        seen_paths = set()
        try:
            with os.scandir(directory_fd) as listing:
                for entry in listing:
                    path = (*prefix, entry.name)
                    seen_paths.add(path)
                    info = os.stat(entry.name, dir_fd=directory_fd, follow_symlinks=False)
                    if stat.S_ISLNK(info.st_mode):
                        raise GraphReadError("EVIDENCE_OUTSIDE_PROJECT")
                    if path in directory_states and stat.S_ISDIR(info.st_mode):
                        child = os.open(entry.name, directory_flags, dir_fd=directory_fd)
                        try:
                            recheck(child, path)
                        finally:
                            os.close(child)
                    elif path in file_states and stat.S_ISREG(info.st_mode):
                        child = os.open(entry.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                                        dir_fd=directory_fd)
                        try:
                            if _file_state(child) != file_states[path]:
                                raise GraphReadError("EVIDENCE_CHANGED")
                        finally:
                            os.close(child)
                    else:
                        raise GraphReadError("EVIDENCE_CHANGED")
            if seen_paths != children[prefix] or _file_state(directory_fd) != expected:
                raise GraphReadError("EVIDENCE_CHANGED")
        except OSError as exc:
            raise _translate_open_error(exc) from exc

    # O_PATH descriptors cannot be passed to listdir; reopen safely from root.
    root_fd = _open_target(root, relative, directory=True)
    try:
        try:
            readable_fd = os.open(".", directory_flags, dir_fd=root_fd)
        except OSError as exc:
            raise _translate_open_error(exc) from exc
        try:
            walk(readable_fd, (), 0)
            recheck(readable_fd, ())
        finally:
            os.close(readable_fd)
        current_fd = _open_target(root, relative, directory=True)
        try:
            if _file_state(current_fd) != directory_states[()]:
                raise GraphReadError("EVIDENCE_CHANGED")
        finally:
            os.close(current_fd)
    finally:
        os.close(root_fd)
    entries.sort(key=lambda entry: tuple(entry["path"].split("/")))
    canonical = json.dumps(entries, ensure_ascii=False, sort_keys=True,
                           separators=(",", ":"), allow_nan=False).encode("utf-8")
    actual = hashlib.sha256(canonical).hexdigest()
    if not hmac.compare_digest(actual, expected_hash):
        raise GraphReadError("EVIDENCE_CHANGED")
    return actual
