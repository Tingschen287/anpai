"""Create the built-in workspace skeleton without replacing existing content."""
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import stat


DIRECTORIES = (
    "00.projects", "01.assets", "02.research", "03.knowledge", "04.share",
    "05.code", "06.team", "07.career", "08.wiki",
)
SKELETON = Path(__file__).resolve().parent / "skeleton"
BRIEF = "# 工作室\n\n记录当前目标、背景和约束。\n".encode("utf-8")


def system_junk_name(name):
    """Finder debris names. Only a regular file with one of these names is ignorable."""
    return name in {".DS_Store", ".localized", "Icon\r"} or name.startswith("._")


def _parts(value):
    if not isinstance(value, str) or not value or "\0" in value or "\\" in value:
        raise ValueError("invalid workspace path")
    path = PurePosixPath(value)
    if path.is_absolute() or path.as_posix() != value or any(part in ("", ".", "..") for part in path.parts):
        raise ValueError("invalid workspace path")
    return path.parts


def _parents(name):
    parent = PurePosixPath(name).parent
    while parent != PurePosixPath("."):
        yield parent.as_posix()
        parent = parent.parent


def _skeleton(enabled, studio, brief):
    studio_parts = _parts(studio)
    brief_parts = _parts(brief)
    if len(studio_parts) != 1 or len(brief_parts) < 2 or brief_parts[0] != studio:
        raise ValueError("brief must be inside studio")
    if studio in DIRECTORIES or studio in {"README.md", "AGENTS.md", "CLAUDE.md", ".gitignore"}:
        raise ValueError("studio conflicts with workspace skeleton")

    directories = set()
    files = {}
    if enabled:
        for source in SKELETON.rglob("*"):
            name = source.relative_to(SKELETON).as_posix()
            if source.is_symlink():
                raise ValueError("workspace skeleton contains a link")
            if source.is_dir():
                directories.add(name)
            elif source.is_file():
                files[name] = source.read_bytes()
            else:
                raise ValueError("workspace skeleton contains a special file")
    files[brief] = BRIEF
    for name in files:
        directories.update(_parents(name))
    return directories, files


def _outside(root, expected_directories, expected_files):
    """Names only. The first entry outside the skeleton conflicts before any file is read."""
    directories = set()
    files = {}

    def visit(directory, prefix=""):
        with os.scandir(directory) as entries:
            for entry in entries:
                name = prefix + entry.name
                if entry.is_symlink():
                    raise FileExistsError(name)
                if entry.is_dir(follow_symlinks=False):
                    if name not in expected_directories:
                        raise FileExistsError(str(root))
                    directories.add(name)
                    visit(entry.path, name + "/")
                elif entry.is_file(follow_symlinks=False):
                    # Root-level junk files do not make an otherwise empty directory nonempty.
                    if prefix == "" and system_junk_name(entry.name):
                        continue
                    if name not in expected_files:
                        raise FileExistsError(str(root))
                    files[name] = Path(entry.path)
                else:
                    raise FileExistsError(name)

    visit(root)
    return directories, files


def _writable(directory):
    if not directory.is_dir() or not os.access(directory, os.W_OK | os.X_OK):
        raise PermissionError(str(directory))


def _prepare(root):
    if os.path.lexists(root):
        if not stat.S_ISDIR(root.lstat().st_mode):
            raise FileExistsError(str(root))
        return False
    parent = root.parent
    while not os.path.lexists(parent):
        if parent == parent.parent:
            raise FileNotFoundError(str(parent))
        parent = parent.parent
    if parent.is_symlink() or not parent.is_dir():
        raise FileExistsError(str(parent))
    _writable(parent)
    return True


def initialize(path, studio, brief, enabled):
    if not isinstance(path, str) or not path or "\0" in path or not os.path.isabs(path):
        raise ValueError("workspace path must be absolute")
    if ".." in path.split("/"):
        raise ValueError("workspace path may not include '..'")
    if not isinstance(enabled, bool):
        raise ValueError("enabled must be boolean")
    root = Path(os.path.abspath(path))
    expected = _skeleton(enabled, studio, brief)
    result = {"id": "workspace:" + hashlib.sha256(
        json.dumps(str(root), ensure_ascii=False).encode("utf-8")).hexdigest()[:24]}

    if _prepare(root):
        root.mkdir(mode=0o700, parents=True)
    else:
        found_directories, found_files = _outside(root, expected[0], expected[1])
        if found_directories or found_files:
            names_match = (found_directories == expected[0]
                           and set(found_files) == set(expected[1]))
            # Bytes are read only when every name is already in the skeleton.
            actual_files = ({name: path.read_bytes() for name, path in found_files.items()}
                            if names_match else None)
            if not names_match or actual_files != expected[1]:
                raise FileExistsError(str(root))
            return result
        _writable(root)

    directories, files = expected
    for name in sorted(directories, key=lambda value: (value.count("/"), value)):
        (root / name).mkdir()
    for name, data in sorted(files.items()):
        with (root / name).open("xb") as stream:
            stream.write(data)
    return result
