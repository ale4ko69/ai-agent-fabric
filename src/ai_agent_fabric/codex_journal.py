"""Append-only evidence for recoverable local Codex adapter operations."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat
from typing import Callable

from .codex_files import observe_file
from .project_git import _sync_directory
from .project_install import _check_path, _json_bytes

EVENTS = ".agent-fabric/codex-project-events.jsonl"


def _snapshot(path: Path):
    if not os.path.lexists(path):
        return None
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) and not getattr(path, "is_junction", lambda: False)():
        _check_path(path.parent, owned=True)
        if hasattr(os, "geteuid") and info.st_uid != os.geteuid():
            raise ValueError(f"Transaction link ownership changed: {path}")
        return {"kind": "link", "device": info.st_dev, "inode": info.st_ino,
                "mode": info.st_mode, "owner": getattr(info, "st_uid", 0), "target": os.readlink(path)}
    info = _check_path(path, owned=True)
    if stat.S_ISDIR(info.st_mode):
        return {"kind": "directory", "device": info.st_dev, "inode": info.st_ino, "mode": info.st_mode}
    if stat.S_ISREG(info.st_mode):
        return {"kind": "file", **observe_file(path)}
    raise ValueError(f"Unexpected transaction path type: {path}")


class Journal:
    def __init__(self, project: Path, plan: dict, *, recovering: bool):
        self.project = project
        self.path = project / EVENTS
        self.plan_hash = hashlib.sha256(_json_bytes(plan)).hexdigest()
        self.index = 1
        if recovering:
            if not os.path.lexists(self.path):
                raise ValueError("Transaction event journal is missing; inspect pending state")
            _check_path(self.path, owned=True)
            raw = self.path.read_bytes()
            if raw and not raw.endswith(b"\n"):
                raise ValueError("Transaction event journal is incomplete")
            self.events = [json.loads(line) for line in raw.splitlines()]
            self.bytes = raw
            if not self.events:
                self._append({"type": "header", "plan": plan})
        else:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            with os.fdopen(os.open(self.path, flags, 0o600), "wb") as stream:
                stream.flush()
                os.fsync(stream.fileno())
            _sync_directory(self.path.parent)
            self.events = []
            self.bytes = b""
            self._append({"type": "header", "plan": plan})
        if not self.events or self.events[0] != {"type": "header", "plan": plan, "plan_sha256": self.plan_hash}:
            raise ValueError("Transaction event journal header is missing or changed")
        for event in self.events:
            if not isinstance(event, dict) or event.get("plan_sha256") != self.plan_hash:
                raise ValueError("Transaction event journal does not match pending plan")

    def _append(self, event: dict) -> None:
        before = _check_path(self.path, owned=True)
        if self.path.read_bytes() != self.bytes:
            raise ValueError("Transaction event journal changed")
        event = {**event, "plan_sha256": self.plan_hash}
        data = (json.dumps(event, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
        flags = os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(self.path, flags), "ab") as stream:
            if not os.path.samestat(before, os.fstat(stream.fileno())):
                raise ValueError("Transaction journal identity changed while opening")
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        self.bytes += data
        self.events.append(event)

    def perform(self, key: str, relative: str, action: Callable[[], None], *, consumed_by: str | None = None) -> None:
        path = self.project / relative
        if self.index < len(self.events):
            intent = self.events[self.index]
            if set(intent) != {"type", "key", "path", "before", "plan_sha256"} or intent["type"] != "intent" or intent["key"] != key or intent["path"] != relative:
                raise ValueError("Unexpected transaction intent")
            self.index += 1
            if self.index < len(self.events):
                done = self.events[self.index]
                if set(done) != {"type", "key", "path", "after", "plan_sha256"} or done["type"] != "done" or done["key"] != key or done["path"] != relative:
                    raise ValueError("Unexpected transaction completion")
                if _snapshot(path) != done["after"]:
                    consumed = next((event for event in self.events[self.index + 1:]
                                     if event.get("type") == "done" and event.get("key") == "publish"
                                     and event.get("path") == consumed_by), None)
                    if (consumed_by is None or _snapshot(path) is not None or consumed is None
                            or consumed.get("after") != done["after"]
                            or _snapshot(self.project / consumed_by) != consumed.get("after")):
                        raise ValueError(f"Completed transaction path changed: {relative}")
                self.index += 1
                return
            if _snapshot(path) != intent["before"]:
                raise ValueError(f"Ambiguous interrupted transaction step: {relative}")
        else:
            self._append({"type": "intent", "key": key, "path": relative, "before": _snapshot(path)})
            self.index += 1
        action()
        self._append({"type": "done", "key": key, "path": relative, "after": _snapshot(path)})
        self.index += 1

    def finish(self) -> None:
        if self.index != len(self.events):
            raise ValueError("Unexpected trailing transaction events")
        _check_path(self.path, owned=True)
        if self.path.read_bytes() != self.bytes:
            raise ValueError("Transaction event journal changed")

    def cleanup(self) -> None:
        self.finish()
        self.path.unlink()
        _sync_directory(self.path.parent)
