"""One opt-in recovery: recreate an absent disposable fixture from a pinned seed.

No shell, database access, directory creation or overwriting existing files.
All paths are beneath the repository's .harmony-fixtures directory; symlinks
are refused component by component. Only digests and paths become evidence.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path, PurePosixPath
import re
import stat

LIMIT = 1024 * 1024
CHECK = "disposable-file-fixture"


def shape(value):
    if not isinstance(value, dict) or set(value) != {"kind", "source", "target", "sha256"}:
        raise ValueError("restoration requires kind, source, target and sha256")
    if value["kind"] != "disposable_file_fixture":
        raise ValueError("only disposable_file_fixture restoration is supported")
    for key in ("source", "target"):
        path = value[key]
        if (not isinstance(path, str) or not re.fullmatch(r"[A-Za-z0-9_./-]{1,240}", path)
                or not path.startswith(".harmony-fixtures/") or ".." in path.split("/")
                or str(PurePosixPath(path)) != path or len(PurePosixPath(path).parts) < 2):
            raise ValueError("restoration paths must be distinct relative .harmony-fixtures files without traversal")
    if value["source"] == value["target"] or not isinstance(value["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", value["sha256"]):
        raise ValueError("restoration requires distinct paths and a SHA256 seed identity")
    return value


def _parent(root, name):
    fd = os.open(Path(root).resolve(), os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in PurePosixPath(name).parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def _read(parent, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError("fixture must be a regular file")
        data = handle.read(LIMIT + 1)
        if len(data) > LIMIT:
            raise ValueError("fixture exceeds one MiB")
        return data


def ready(root, contract):
    """Bounded read-only identity check; no data or exception text exposed."""
    try:
        shape(contract)
        fd = _parent(root, contract["target"])
        try:
            return hashlib.sha256(_read(fd, PurePosixPath(contract["target"]).name)).hexdigest() == contract["sha256"]
        finally:
            os.close(fd)
    except (OSError, ValueError):
        return False


def restore(root, contract):
    shape(contract)
    source = _parent(root, contract["source"])
    try:
        data = _read(source, PurePosixPath(contract["source"]).name)
    finally:
        os.close(source)
    if hashlib.sha256(data).hexdigest() != contract["sha256"]:
        raise ValueError("approved seed identity changed")
    parent = _parent(root, contract["target"])
    try:
        name = PurePosixPath(contract["target"]).name
        try:
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        except FileExistsError:
            if hashlib.sha256(_read(parent, name)).hexdigest() != contract["sha256"]:
                raise ValueError("existing fixture differs; overwriting requires human action") from None
        else:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.fsync(parent)
    finally:
        os.close(parent)
    if not ready(root, contract):
        raise ValueError("restored fixture identity could not be verified")
