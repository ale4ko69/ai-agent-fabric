"""File observations and publication for the project-local Codex adapter.

These primitives intentionally do not follow links and do not infer ownership
from a filename.  Callers supply and persist the reviewed identity and digest.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import stat
from typing import Any

from .project_install import _check_path
from .project_git import _sync_directory


def observe_file(path: Path) -> dict[str, Any] | None:
    """Read an ordinary single-link file while checking its identity.

    A missing destination is represented as None. Symlinks, reparse points,
    directories and hard links are rejected rather than opened or followed.
    """
    if not os.path.lexists(path):
        return None
    before = _check_path(path, owned=True)
    if not stat.S_ISREG(before.st_mode):
        raise ValueError(f"Expected an ordinary file: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not os.path.samestat(before, opened):
            raise ValueError(f"File identity changed while opening: {path}")
        data = stream.read()
        after = os.fstat(stream.fileno())
    current = _check_path(path, owned=True)
    if (not os.path.samestat(opened, after) or not os.path.samestat(opened, current)
            or opened.st_size != after.st_size or opened.st_mtime_ns != after.st_mtime_ns):
        raise ValueError(f"File changed while reading: {path}")
    return {"device": opened.st_dev, "inode": opened.st_ino, "mode": opened.st_mode,
            "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def backup_name(path: Path) -> Path:
    """Select a deterministic, currently unused backup without reserving it."""
    for number in range(1, 1000000):
        candidate = path.with_name(f"{path.name}.user-backup.{number}")
        if not os.path.lexists(candidate):
            aliases = [p for p in candidate.parent.iterdir()
                       if p.name.casefold() == candidate.name.casefold()]
            if not aliases:
                return candidate
    raise ValueError(f"No available backup name for {path}")


def backup_file(path: Path, expected: dict[str, Any], backup: Path) -> None:
    """Create an exclusive, verified copy; never replace an earlier backup."""
    if backup.parent != path.parent or observe_file(path) != expected:
        raise ValueError(f"File changed since preview: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags), "rb") as source:
        opened = os.fstat(source.fileno())
        if (opened.st_dev, opened.st_ino) != (expected["device"], expected["inode"]):
            raise ValueError(f"File identity changed while backing up: {path}")
        data = source.read()
    if hashlib.sha256(data).hexdigest() != expected["sha256"] or observe_file(path) != expected:
        raise ValueError(f"File changed while backing up: {path}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(backup, flags, 0o600), "wb") as destination:
        destination.write(data)
        destination.flush()
        os.fsync(destination.fileno())
    _sync_directory(backup.parent)
    if observe_file(backup)["sha256"] != expected["sha256"]:
        raise ValueError(f"Backup verification failed: {backup}")


def stage_file(path: Path, data: bytes) -> None:
    """Exclusively create and sync a staging file before recording its identity."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags, 0o600), "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    _sync_directory(path.parent)


def publish_file(path: Path, expected: dict[str, Any] | None, data: bytes,
                 *, staged: dict[str, Any] | None = None) -> None:
    """Publish verified bytes after a fresh observation, using an exclusive temp.

    External writers must still be stopped: ordinary filesystem APIs do not
    provide a portable atomic compare-and-swap for an existing path.
    """
    if observe_file(path) != expected:
        raise ValueError(f"File changed since preview: {path}")
    temporary = path.with_name(path.name + ".fabric-new")
    if staged is None:
        stage_file(temporary, data)
        staged = observe_file(temporary)
    if (staged is None or observe_file(temporary) != staged or
            staged["sha256"] != hashlib.sha256(data).hexdigest()):
        raise ValueError(f"Staged file identity or contents changed: {temporary}")
    if observe_file(path) != expected:
        raise ValueError(f"File changed before publication: {path}")
    if observe_file(temporary) != staged:
        raise ValueError(f"Staged file changed before publication: {temporary}")
    if expected is None:
        # Linking is an atomic create-if-absent and cannot overwrite a new file.
        os.link(temporary, path)
        temporary.unlink()
    else:
        os.replace(temporary, path)
    _sync_directory(path.parent)
    actual = observe_file(path)
    if actual is None or actual["sha256"] != hashlib.sha256(data).hexdigest():
        raise ValueError(f"Published file verification failed: {path}")

