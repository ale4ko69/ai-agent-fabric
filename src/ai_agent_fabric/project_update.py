"""Project-only update planning from an explicitly trusted source checkout."""

from __future__ import annotations

import hashlib
import json
import os
import base64
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
import sqlite3
import stat
from typing import Any

from . import distribution
from .agent_profiles import default_profiles
from .clients import detect_client
from .codex_project import AGENT_DIRECTORY, PERSONAS, PENDING, RECEIPT, _links, codex_project_status, render_project_agents
from .environment import detect_environment
from .gates import default_gates
from .memory import MEMORY_SCHEMA_VERSION
from .project_git import MEMORY_PATH, MEMORY_SIDECARS, project_git_plan
from .project_install import (LAUNCHER, PROJECT_RECEIPT, PROJECT_RELEASE_EPOCH, RUNTIME_DIRECTORY,
    _check_case_alias, _check_path, _digest, _json_bytes, _launcher, _portable_component, _runtime_exclude_paths,
    _snapshot, checked_directory, load_project_installation, observe_runtime_git_ownership)


UPDATE_JOURNAL = ".agent-fabric/project-update.json"
UPDATE_DIRECTORY = ".agent-fabric/project-update"
UPDATE_LOCK = ".agent-fabric/project-update.lock"
UPDATE_COMMITTED = ".agent-fabric/project-update-committed.json"
UPDATE_CLEAN = ".agent-fabric/project-update-clean.json"
# Windows byte-range locks are mandatory even for other handles in this process.
# Lock well beyond the small ownership record so its bytes remain readable.
UPDATE_LOCK_OFFSET = 1 << 40


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _lock_bytes(project: Path) -> bytes:
    info = project.stat()
    return _json_bytes({"schema_version": 1, "mode": "project-update-lock",
                        "project_root": str(project), "device": info.st_dev, "inode": info.st_ino})


def _observe_lock(project: Path) -> None:
    lock = project / UPDATE_LOCK
    _check_case_alias(lock)
    if os.path.lexists(lock):
        if not stat.S_ISREG(_check_path(lock, owned=True).st_mode) or lock.read_bytes() != _lock_bytes(project):
            raise ValueError("Project update lock ownership conflict")


@contextmanager
def _exclusive_update_lock(project: Path):
    """Serialize updater and recovery processes with an OS-released file lock.

    The small ownership-checked lock file persists after completion so its inode
    cannot be replaced between unlocking and cleanup; no process is terminated.
    """
    lock = project / UPDATE_LOCK
    _observe_lock(project)
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(lock, flags | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        descriptor = os.open(lock, flags)
    else:
        try:
            with os.fdopen(os.dup(descriptor), "wb") as stream:
                stream.write(_lock_bytes(project))
                stream.flush()
                os.fsync(stream.fileno())
            _sync_directory(lock.parent)
        except BaseException:
            os.close(descriptor)
            raise
    try:
        if os.name == "nt":
            import msvcrt
            os.lseek(descriptor, UPDATE_LOCK_OFFSET, os.SEEK_SET)
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
        elif os.name == "posix":
            import fcntl
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            raise ValueError("Update locking is unavailable on this host")
        _observe_lock(project)
        if not os.path.samestat(os.fstat(descriptor), lock.lstat()):
            raise ValueError("Project update lock changed during acquisition")
        yield
    finally:
        os.close(descriptor)


def _sync_directory(directory: Path) -> None:
    """Flush directory metadata where the platform supports directory fsync."""
    if os.name == "nt":
        return
    descriptor = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _replace_owned(path: Path, expected: bytes, replacement: bytes, temporary: Path) -> None:
    """Replace only a verified ordinary file with the expected preimage.

    The offline requirement remains necessary: checks and replacement are not
    a cross-process compare-and-swap, and the old launcher does not take our lock.
    """
    before = _check_path(path, owned=True)
    if not stat.S_ISREG(before.st_mode) or path.read_bytes() != expected:
        raise ValueError(f"Owned file changed before replacement: {path}")
    if temporary.parent != path.parent:
        raise ValueError("Replacement temporary must be in the destination directory")
    # Its exact name and expected contents must already be in the durable
    # journal; an interrupted write is never silently removed by this helper.
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(temporary, flags, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        if hasattr(os, "fchmod"):
            os.fchmod(stream.fileno(), stat.S_IMODE(before.st_mode))
        stream.write(replacement)
        stream.flush()
        os.fsync(stream.fileno())
    current = _check_path(path, owned=True)
    if not os.path.samestat(before, current) or path.read_bytes() != expected:
        raise ValueError(f"Owned file changed during replacement: {path}")
    _check_path(temporary, owned=True)
    if temporary.read_bytes() != replacement:
        raise ValueError(f"Replacement temporary changed: {temporary}")
    os.replace(temporary, path)
    _sync_directory(path.parent)


def _memory_state(project: Path) -> dict[str, Any]:
    path = project / MEMORY_PATH
    _check_path(path, owned=True)
    data = path.read_bytes()
    if (len(data) < 100 or data[:16] != b"SQLite format 3\0" or data[18:20] != b"\x01\x01"
            or any(os.path.lexists(project / item) for item in MEMORY_SIDECARS)):
        raise ValueError("Memory must be quiescent SQLite in delete journal mode without sidecars")
    # Immutable prevents SQLite from creating a journal or recovering a hot one
    # during a preview; sidecars are rejected both before and after the read.
    uri = path.as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True, timeout=0)) as connection:
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        mode = str(connection.execute("PRAGMA journal_mode").fetchone()[0]).lower()
    if mode != "delete":
        raise ValueError("Project update requires SQLite delete journal mode for exclusive access")
    if path.read_bytes() != data or any(os.path.lexists(project / item) for item in MEMORY_SIDECARS):
        raise ValueError("Memory changed during update preview")
    return {"schema_version": version, "journal_mode": mode, "sha256": _sha(data)}


def _memory_logical_digest(connection: sqlite3.Connection) -> str:
    """Digest schema, every table row and SQLite value types in canonical order.

    Version the encoding: recovery must refuse a future encoding it cannot
    reproduce. This reads through the caller's locked connection, including
    uncommitted migration changes. Unsupported values fail closed.
    """
    def typed(value: Any) -> list[Any]:
        if value is None:
            return ["null"]
        if isinstance(value, int):
            return ["integer", str(value)]
        if isinstance(value, float):
            return ["real", value.hex()]
        if isinstance(value, str):
            return ["text", value]
        if isinstance(value, bytes):
            return ["blob", value.hex()]
        raise ValueError("Unsupported SQLite value while computing recovery digest")

    def encode(value: Any) -> bytes:
        return json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode("ascii")

    schema = [tuple(row) for row in connection.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name, tbl_name"
    )]
    tables = sorted(row[1] for row in schema if row[0] == "table")
    identity = [int(connection.execute("PRAGMA user_version").fetchone()[0]),
                int(connection.execute("PRAGMA application_id").fetchone()[0]),
                str(connection.execute("PRAGMA encoding").fetchone()[0])]
    digest = hashlib.sha256()
    digest.update(encode(["fabric-sqlite-logical-v1", identity, schema]))
    for name in tables:
        quoted = '"' + name.replace('"', '""') + '"'
        if any(row[6] == 1 for row in connection.execute(f"PRAGMA table_xinfo({quoted})")):
            raise ValueError(f"Cannot canonically digest a table with hidden virtual columns: {name}")
        rows = []
        for row in connection.execute(f"SELECT * FROM {quoted}"):
            rows.append(hashlib.sha256(encode([typed(value) for value in row])).hexdigest())
        digest.update(encode([name, sorted(rows)]))
    return digest.hexdigest()


def _check_memory_integrity(connection: sqlite3.Connection) -> None:
    result = [row[0] for row in connection.execute("PRAGMA integrity_check")]
    if result != ["ok"]:
        raise ValueError("SQLite integrity check failed; project update cannot proceed")


@contextmanager
def _exclusive_memory(project: Path, expected: dict[str, Any]):
    """Retain a SQLite exclusive locking mode across commit until close.

    The caller owns commit and journal ordering. A future validation phase must
    exercise this invariant on every supported platform and SQLite version.
    """
    if _memory_state(project) != expected:
        raise ValueError("Memory changed since update preview")
    connection = sqlite3.connect(project / MEMORY_PATH, timeout=0)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        if str(connection.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "delete":
            raise ValueError("Exclusive update requires SQLite delete journal mode")
        if str(connection.execute("PRAGMA locking_mode=EXCLUSIVE").fetchone()[0]).lower() != "exclusive":
            raise ValueError("SQLite did not grant exclusive locking mode")
        connection.execute("BEGIN EXCLUSIVE")
        if int(connection.execute("PRAGMA user_version").fetchone()[0]) != expected["schema_version"]:
            raise ValueError("Memory schema changed while acquiring exclusive access")
        if _sha((project / MEMORY_PATH).read_bytes()) != expected["sha256"]:
            raise ValueError("Memory changed while acquiring exclusive access")
        yield connection
    finally:
        if connection.in_transaction:
            connection.rollback()
        connection.close()


def _recovery_memory_snapshot(project: Path) -> dict[str, Any]:
    """Observe a database and possible rollback journal without opening SQLite."""
    result = {}
    for relative in (MEMORY_PATH, *MEMORY_SIDECARS):
        path = project / relative
        if not os.path.lexists(path):
            result[relative] = None
            continue
        info = _check_path(path, owned=True)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Memory recovery path is not an ordinary file: {relative}")
        data = path.read_bytes()
        result[relative] = {"device": info.st_dev, "inode": info.st_ino, "size": len(data), "sha256": _sha(data)}
        if relative == MEMORY_PATH and (len(data) < 100 or data[:16] != b"SQLite format 3\0" or data[18:20] != b"\x01\x01"):
            raise ValueError("Recovery requires a SQLite database in delete journal mode")
    if result[MEMORY_PATH] is None or result[MEMORY_PATH + "-wal"] is not None or result[MEMORY_PATH + "-shm"] is not None:
        raise ValueError("Missing database or unsupported SQLite WAL sidecars")
    return result


@contextmanager
def _exclusive_recovery_memory(project: Path, expected: dict[str, Any]):
    """Allow SQLite's own hot-journal recovery only after a reviewed snapshot."""
    if _recovery_memory_snapshot(project) != expected:
        raise ValueError("Memory or its rollback journal changed since recovery preview")
    connection = sqlite3.connect(project / MEMORY_PATH, timeout=0)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        if str(connection.execute("PRAGMA locking_mode=EXCLUSIVE").fetchone()[0]).lower() != "exclusive":
            raise ValueError("SQLite did not grant exclusive locking mode")
        # SQLite itself handles a hot rollback journal during acquisition. Never
        # delete, truncate or replace that sidecar directly.
        connection.execute("BEGIN EXCLUSIVE")
        if str(connection.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "delete":
            raise ValueError("Recovery requires SQLite delete journal mode")
        _check_memory_integrity(connection)
        yield connection
    finally:
        if connection.in_transaction:
            connection.rollback()
        connection.close()


def _release_snapshot(project: Path, source: Path, version: str) -> tuple[dict[str, bytes], set[str], str]:
    prefix = f"{RUNTIME_DIRECTORY}/releases/{version}"
    files, dirs = _snapshot(source, prefix)
    profiles = default_profiles()
    files[f"{prefix}/core/agent-profiles.json"] = _json_bytes(profiles)
    files[f"{prefix}/core/gates.json"] = _json_bytes(default_gates())
    companions = {persona: files[f"{prefix}/docs/agents/{persona}.md"] for persona in PERSONAS.values()}
    rendered = render_project_agents(profiles, companions)
    files.update({f"{prefix}/{AGENT_DIRECTORY}/{persona}.toml": data for persona, data in rendered.items()})
    manifest = {
        "schema_version": 2, "version": version, "created_at": PROJECT_RELEASE_EPOCH,
        "memory": {"schema_version": MEMORY_SCHEMA_VERSION, "minimum_compatible": 0},
        "files": {name.removeprefix(prefix + "/"): _sha(data)
                  for name, data in sorted(files.items()) if name.startswith(prefix + "/")},
    }
    data = _json_bytes(manifest)
    files[f"{prefix}/release-manifest.json"] = data
    for name in list(files):
        dirs.update(str(parent) for parent in PurePosixPath(name).parents if str(parent) != ".")
    return files, dirs, _sha(data)


def project_update_preview(target: str | Path, source_root: str | Path) -> dict[str, Any]:
    """Read-only preview of the complete target ownership and target release."""
    project = checked_directory(target, owned=True)
    source = checked_directory(source_root)
    if not distribution._source_owns_installer(source):
        raise ValueError("Use the source runner belonging to the selected trusted checkout")
    reserved = (UPDATE_JOURNAL, UPDATE_DIRECTORY, UPDATE_COMMITTED, UPDATE_CLEAN, PENDING)
    for name in reserved:
        _check_case_alias(project / name)
    if any(os.path.lexists(project / name) for name in reserved):
        raise ValueError("An incomplete project operation requires recovery before update")
    _observe_lock(project)
    receipt = load_project_installation(project)
    _, old_hashes = observe_runtime_git_ownership(project)
    adapter = codex_project_status(project)
    if adapter["file_installation"] in {"incomplete", "invalid"}:
        raise ValueError(f"Codex adapter ownership conflict: {adapter}")
    adapter_owned = adapter["file_installation"] == "installed"
    adapter_digest = None
    if adapter_owned:
        _check_path(project / RECEIPT, owned=True)
        adapter_digest = _sha((project / RECEIPT).read_bytes())
    version = distribution._source_version(source)
    distribution._validate_version(version)
    if not _portable_component(version) or version == receipt["fabric_release"]:
        raise ValueError("Target release must have a new portable version")
    _check_case_alias(project / RUNTIME_DIRECTORY / "releases" / version)
    if os.path.lexists(project / RUNTIME_DIRECTORY / "releases" / version):
        raise ValueError("Target release path already exists")
    source_digest = distribution.release_source_digest(source)
    files, directories, manifest_hash = _release_snapshot(project, source, version)
    old_binding = project / ".agent-fabric/fabric-binding.json"
    _check_path(old_binding, owned=True)
    binding = json.loads(old_binding.read_text(encoding="utf-8"))
    binding["fabric_release"] = version
    distribution.validate_project_binding(binding)
    memory = _memory_state(project)
    old_manifest = distribution._validate_installed_release(project / RUNTIME_DIRECTORY, receipt["fabric_release"])
    old_memory = old_manifest["memory"]
    if memory["schema_version"] > old_memory["schema_version"] or memory["schema_version"] < old_memory["minimum_compatible"]:
        raise ValueError("Memory schema is not compatible with the current release")
    if memory["schema_version"] > MEMORY_SCHEMA_VERSION:
        raise ValueError("Memory schema is newer than the target release")
    environment = detect_environment()
    record_paths = [PROJECT_RECEIPT, ".agent-fabric/fabric-binding.json",
                    f"{RUNTIME_DIRECTORY}/installation.json", LAUNCHER]
    if adapter_owned:
        record_paths.append(RECEIPT)
        record_paths.extend(link["path"] for link in _links(receipt["fabric_release"]))
    temporary_paths = [name + ".fabric-update.tmp" for name in record_paths]
    for relative in temporary_paths:
        _check_case_alias(project / relative)
        if os.path.lexists(project / relative):
            raise ValueError(f"Update temporary path already exists: {relative}")
    planned_paths = [*_runtime_exclude_paths(files), UPDATE_JOURNAL, UPDATE_DIRECTORY, UPDATE_LOCK,
                     UPDATE_COMMITTED, UPDATE_CLEAN, *temporary_paths]
    git = project_git_plan(project, environment, planned_paths, reserved=(RUNTIME_DIRECTORY,))
    stat = project.stat()
    plan = {
        "schema_version": 1, "project_root": str(project), "source_root": str(source),
        "target_identity": {"device": stat.st_dev, "inode": stat.st_ino, "mode": stat.st_mode,
                            "owner": getattr(stat, "st_uid", 0)},
        "from_release": receipt["fabric_release"], "to_release": version,
        "source_sha256": source_digest, "manifest_sha256": manifest_hash,
        "old_hashes": old_hashes, "binding_sha256": _sha(old_binding.read_bytes()),
        "adapter": {"state": adapter["file_installation"], "receipt_sha256": adapter_digest,
                    "old_links": _links(receipt["fabric_release"]) if adapter_owned else [],
                    "new_links": _links(version) if adapter_owned else []},
        "memory": {**memory, "to_schema": MEMORY_SCHEMA_VERSION,
                   "migration_required": memory["schema_version"] < MEMORY_SCHEMA_VERSION,
                   "rollback_limit": "refuse if migrated memory exceeds the old release"},
        "files": {name: _sha(data) for name, data in sorted(files.items())},
        "directories": sorted(directories), "temporary_paths": temporary_paths, "git": git,
        "environment": environment.kind, "detected_clients": list(detect_client(project).candidates),
        "offline_required": True,
        "offline_notice": "Close all clients and automation until update or recovery completes; process checks cannot prevent a new legacy process from starting.",
    }
    if distribution.release_source_digest(source) != source_digest:
        raise ValueError("Source changed while preparing update preview")
    plan["preview_sha256"] = _digest(plan)
    return plan


def _target_records(project: Path, plan: dict[str, Any], release_files: dict[str, bytes],
                    directories: set[str], old_records: dict[str, bytes] | None = None) -> dict[str, bytes]:
    """Prepare replacement records from verified old records and the reviewed plan."""
    from .project_install import validate_project_installation
    receipt = (load_project_installation(project) if old_records is None else
               json.loads(old_records[PROJECT_RECEIPT].decode("utf-8")))
    validate_project_installation(receipt)
    if receipt["project_root"] != str(project) or receipt["fabric_release"] != plan["from_release"]:
        raise ValueError("Old project receipt does not match journal identity")
    old_prefix = f"{RUNTIME_DIRECTORY}/releases/{plan['from_release']}"
    new_prefix = f"{RUNTIME_DIRECTORY}/releases/{plan['to_release']}"
    retained_files = {name for name in receipt["files"] if not name.startswith(old_prefix + "/")}
    retained_dirs = {name for name in receipt["directories"] if name != old_prefix and not name.startswith(old_prefix + "/")}
    receipt.update({
        "fabric_release": plan["to_release"], "source_sha256": plan["source_sha256"],
        "preview_sha256": plan["preview_sha256"],
        "files": sorted(retained_files | set(release_files)),
        "directories": sorted(retained_dirs | directories),
    })
    validate_project_installation(receipt)
    binding_path = ".agent-fabric/fabric-binding.json"
    binding_data = ((project / binding_path).read_bytes() if old_records is None else old_records[binding_path])
    binding = json.loads(binding_data.decode("utf-8"))
    distribution.validate_project_binding(binding)
    if binding["fabric_release"] != plan["from_release"] or binding["client"] != receipt["client"]:
        raise ValueError("Old project binding does not match journal identity")
    binding["fabric_release"] = plan["to_release"]
    distribution.validate_project_binding(binding)
    registry = {"schema_version": 1, "fabric_home": str(project / RUNTIME_DIRECTORY),
                "current_release": plan["to_release"], "releases": [{
                    "version": plan["to_release"], "path": f"releases/{plan['to_release']}",
                    "manifest_sha256": plan["manifest_sha256"],
                }]}
    distribution.validate_installation_manifest(registry)
    result = {
        PROJECT_RECEIPT: _json_bytes(receipt),
        ".agent-fabric/fabric-binding.json": _json_bytes(binding),
        f"{RUNTIME_DIRECTORY}/installation.json": _json_bytes(registry),
        LAUNCHER: _launcher(project, project / new_prefix, plan["manifest_sha256"]).encode("utf-8"),
    }
    if plan["adapter"]["state"] == "installed":
        from .codex_project import validate_codex_project_installation
        adapter_data = ((project / RECEIPT).read_bytes() if old_records is None else old_records[RECEIPT])
        adapter = json.loads(adapter_data.decode("utf-8"))
        validate_codex_project_installation(adapter)
        if adapter["project_root"] != str(project) or adapter["fabric_release"] != plan["from_release"]:
            raise ValueError("Old adapter receipt does not match journal identity")
        adapter.update({"fabric_release": plan["to_release"], "release_manifest_sha256": plan["manifest_sha256"],
                        "preview_sha256": plan["preview_sha256"], "links": plan["adapter"]["new_links"]})
        validate_codex_project_installation(adapter)
        result[RECEIPT] = _json_bytes(adapter)
    return result


def _git_preimages(plan: dict[str, Any]) -> tuple[bytes | None, bytes | None]:
    """Reconstruct only the reviewed Fabric-owned append, preserving prior bytes."""
    git = plan["git"]
    if git["status"] != "append":
        return None, None
    from .project_git import _exclude_bytes
    path = Path(git["exclude"])
    original = _exclude_bytes(path)
    if (_sha(original) if original is not None else None) != git["exclude_sha256"]:
        raise ValueError("Git exclusions changed since update preview")
    base = original or b""
    newline = b"\r\n" if b"\r\n" in base else b"\n"
    if base and not base.endswith(b"\n"):
        base += newline
    replacement = base + newline.join(os.fsencode(item) for item in [
        "# AI Agent Fabric project installation", *git["rules"],
    ]) + newline
    return original, replacement


def _prepare_journal(project: Path, source: Path, plan: dict[str, Any],
                     connection: sqlite3.Connection) -> tuple[dict[str, Any], dict[str, bytes]]:
    """Prepare an immutable journal payload while the database remains locked.

    No journal is published by this helper. Its caller must durably publish the
    complete payload before touching any existing project-owned file or committing
    migration. Both logical database digests are captured in the same transaction.
    """
    from .memory import migrate_connection

    _check_memory_integrity(connection)
    before = _memory_logical_digest(connection)
    migration_timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    if plan["memory"]["migration_required"]:
        migrate_connection(connection, migration_timestamp=migration_timestamp)
    _check_memory_integrity(connection)
    after = _memory_logical_digest(connection)
    if not connection.in_transaction:
        raise ValueError("Memory migration released the exclusive transaction")
    if distribution.release_source_digest(source) != plan["source_sha256"]:
        raise ValueError("Source changed before preparing update journal")
    files, directories, manifest_hash = _release_snapshot(project, source, plan["to_release"])
    if manifest_hash != plan["manifest_sha256"] or {name: _sha(data) for name, data in sorted(files.items())} != plan["files"]:
        raise ValueError("Release snapshot changed before preparing update journal")
    target = _target_records(project, plan, files, directories)
    records = {}
    for name, data in sorted(target.items()):
        path = project / name
        _check_path(path, owned=True)
        old = path.read_bytes()
        expected = plan["binding_sha256"] if name == ".agent-fabric/fabric-binding.json" else (
            plan["adapter"]["receipt_sha256"] if name == RECEIPT else plan["old_hashes"].get(name)
        )
        if _sha(old) != expected:
            raise ValueError(f"Owned record changed before journal preparation: {name}")
        records[name] = {"old": base64.b64encode(old).decode("ascii"),
                         "new": base64.b64encode(data).decode("ascii")}
    old_manifest = project / RUNTIME_DIRECTORY / "releases" / plan["from_release"] / "release-manifest.json"
    _check_path(old_manifest, owned=True)
    old_data = old_manifest.read_bytes()
    if _sha(old_data) != plan["old_hashes"][old_manifest.relative_to(project).as_posix()]:
        raise ValueError("Old release manifest changed before journal preparation")
    git_old, git_new = _git_preimages(plan)
    def encoded(value: bytes | None) -> str | None:
        return base64.b64encode(value).decode("ascii") if value is not None else None
    payload = {
        "schema_version": 1, "mode": "project-runtime-update", "plan": plan,
        "memory": {"digest_format": "fabric-sqlite-logical-v1", "pre_sha256": before,
                   "post_sha256": after, "migration_timestamp": migration_timestamp},
        "old_manifest": encoded(old_data), "records": records,
        "git": {"old": encoded(git_old), "new": encoded(git_new)},
    }
    return payload, files


def _validate_journal(project: Path, source: Path, payload: dict[str, Any]) -> tuple[dict[str, bytes], dict[str, bytes], dict[str, bytes]]:
    """Validate a journal without trusting its paths or replacement contents."""
    if not isinstance(payload, dict) or set(payload) != {"schema_version", "mode", "plan", "memory", "old_manifest", "records", "git"}:
        raise ValueError("Unexpected project update journal shape")
    if payload["schema_version"] != 1 or payload["mode"] != "project-runtime-update":
        raise ValueError("Unsupported project update journal")
    plan = payload["plan"]
    if not isinstance(plan, dict) or plan.get("schema_version") != 1:
        raise ValueError("Invalid journal plan")
    digest = plan.get("preview_sha256")
    if not isinstance(digest, str) or digest != _digest({key: value for key, value in plan.items() if key != "preview_sha256"}):
        raise ValueError("Journal preview digest mismatch")
    identity = project.stat()
    if plan.get("project_root") != str(project) or plan.get("source_root") != str(source) or plan.get("target_identity") != {
        "device": identity.st_dev, "inode": identity.st_ino, "mode": identity.st_mode,
        "owner": getattr(identity, "st_uid", 0),
    }:
        raise ValueError("Journal project or source identity mismatch")
    if not distribution._source_owns_installer(source) or distribution.release_source_digest(source) != plan.get("source_sha256"):
        raise ValueError("Journal requires its original trusted source snapshot")
    old_version, new_version = plan["from_release"], plan["to_release"]
    for version in (old_version, new_version):
        if not isinstance(version, str) or not _portable_component(version):
            raise ValueError("Invalid journal release identity")
        distribution._validate_version(version)
    if old_version == new_version or distribution._source_version(source) != new_version:
        raise ValueError("Journal release identity mismatch")
    files, directories, manifest_hash = _release_snapshot(project, source, new_version)
    if plan.get("files") != {name: _sha(data) for name, data in sorted(files.items())} or plan.get("directories") != sorted(directories) or plan.get("manifest_sha256") != manifest_hash:
        raise ValueError("Journal target release differs from trusted source")
    memory = payload["memory"]
    if not isinstance(memory, dict) or set(memory) != {"digest_format", "pre_sha256", "post_sha256", "migration_timestamp"} or memory["digest_format"] != "fabric-sqlite-logical-v1":
        raise ValueError("Unsupported journal memory digest")
    try:
        parsed = datetime.strptime(memory["migration_timestamp"], "%Y-%m-%d %H:%M:%S")
        if parsed.strftime("%Y-%m-%d %H:%M:%S") != memory["migration_timestamp"]:
            raise ValueError("Non-canonical timestamp")
    except (ValueError, TypeError) as error:
        raise ValueError("Invalid journal migration timestamp") from error
    from .project_install import DIGEST_PATTERN
    if any(not isinstance(memory[name], str) or not DIGEST_PATTERN.fullmatch(memory[name]) for name in ("pre_sha256", "post_sha256")):
        raise ValueError("Invalid journal memory digest")
    adapter = plan["adapter"]
    has_adapter = adapter["state"] == "installed"
    if adapter["state"] not in {"installed", "absent", "unmanaged"} or adapter["old_links"] != (_links(old_version) if has_adapter else []) or adapter["new_links"] != (_links(new_version) if has_adapter else []):
        raise ValueError("Invalid journal adapter inventory")
    expected_paths = {PROJECT_RECEIPT, ".agent-fabric/fabric-binding.json", f"{RUNTIME_DIRECTORY}/installation.json", LAUNCHER}
    if has_adapter:
        expected_paths.add(RECEIPT)
    if not isinstance(payload["records"], dict) or set(payload["records"]) != expected_paths:
        raise ValueError("Unexpected journal record paths")
    def decode(value: Any) -> bytes:
        if not isinstance(value, str):
            raise ValueError("Invalid journal preimage")
        try:
            return base64.b64decode(value, validate=True)
        except (ValueError, TypeError) as error:
            raise ValueError("Invalid journal encoding") from error
    old_records, new_records = {}, {}
    for name, pair in payload["records"].items():
        if not isinstance(pair, dict) or set(pair) != {"old", "new"}:
            raise ValueError("Invalid journal record pair")
        old_records[name], new_records[name] = decode(pair["old"]), decode(pair["new"])
        expected = plan["binding_sha256"] if name == ".agent-fabric/fabric-binding.json" else (
            adapter["receipt_sha256"] if name == RECEIPT else plan["old_hashes"].get(name))
        if _sha(old_records[name]) != expected:
            raise ValueError(f"Journal record preimage digest mismatch: {name}")
    if new_records != _target_records(project, plan, files, directories, old_records):
        raise ValueError("Journal replacement records do not match the approved release")
    manifest_data = decode(payload["old_manifest"])
    old_prefix = f"{RUNTIME_DIRECTORY}/releases/{old_version}"
    if _sha(manifest_data) != plan["old_hashes"].get(old_prefix + "/release-manifest.json"):
        raise ValueError("Old release manifest preimage digest mismatch")
    manifest = json.loads(manifest_data.decode("utf-8"))
    if (not isinstance(manifest, dict) or manifest.get("schema_version") != 2 or manifest.get("version") != old_version or
            not isinstance(manifest.get("files"), dict) or not isinstance(manifest.get("memory"), dict) or
            set(manifest["memory"]) != {"schema_version", "minimum_compatible"} or
            any(type(manifest["memory"][key]) is not int or manifest["memory"][key] < 0
                for key in ("schema_version", "minimum_compatible")) or
            manifest["memory"]["minimum_compatible"] > manifest["memory"]["schema_version"]):
        raise ValueError("Invalid old release manifest")
    memory_plan = plan["memory"]
    if (memory_plan["to_schema"] != MEMORY_SCHEMA_VERSION or
            not manifest["memory"]["minimum_compatible"] <= memory_plan["schema_version"] <= manifest["memory"]["schema_version"] or
            memory_plan["schema_version"] > MEMORY_SCHEMA_VERSION or
            memory_plan["migration_required"] != (memory_plan["schema_version"] < MEMORY_SCHEMA_VERSION)):
        raise ValueError("Journal memory compatibility is invalid")
    for name, expected in manifest["files"].items():
        if (not isinstance(name, str) or PurePosixPath(name).is_absolute() or str(PurePosixPath(name)) != name or
                any(not _portable_component(part) for part in PurePosixPath(name).parts) or
                not isinstance(expected, str) or not DIGEST_PATTERN.fullmatch(expected)):
            raise ValueError("Unsafe old release manifest path or digest")
    old_registry = json.loads(old_records[f"{RUNTIME_DIRECTORY}/installation.json"].decode("utf-8"))
    distribution.validate_installation_manifest(old_registry)
    if old_registry["fabric_home"] != str(project / RUNTIME_DIRECTORY) or old_registry["current_release"] != old_version or len(old_registry["releases"]) != 1 or old_registry["releases"][0]["manifest_sha256"] != _sha(manifest_data):
        raise ValueError("Old runtime registry does not match journal manifest")
    legacy = {_launcher(project, project / old_prefix, _sha(manifest_data), transaction_guard=guard).encode("utf-8") for guard in (False, True)}
    if old_records[LAUNCHER] not in legacy:
        raise ValueError("Old launcher does not match a supported pinned template")
    old_receipt = json.loads(old_records[PROJECT_RECEIPT].decode("utf-8"))
    expected_old_runtime = {LAUNCHER, f"{RUNTIME_DIRECTORY}/installation.json", old_prefix + "/release-manifest.json",
                            *(old_prefix + "/" + name for name in manifest["files"])}
    if {name for name in old_receipt["files"] if name.startswith(RUNTIME_DIRECTORY + "/")} != expected_old_runtime:
        raise ValueError("Old runtime inventory does not match its manifest")
    if has_adapter:
        old_adapter = json.loads(old_records[RECEIPT].decode("utf-8"))
        if old_adapter["release_manifest_sha256"] != _sha(manifest_data):
            raise ValueError("Old adapter does not match its release manifest")
    temporary = [name + ".fabric-update.tmp" for name in [PROJECT_RECEIPT,
        ".agent-fabric/fabric-binding.json", f"{RUNTIME_DIRECTORY}/installation.json", LAUNCHER,
        *([RECEIPT, *(link["path"] for link in _links(old_version))] if has_adapter else [])]]
    if plan.get("temporary_paths") != temporary:
        raise ValueError("Unexpected journal temporary paths")
    expected_git_paths = [*_runtime_exclude_paths(files), UPDATE_JOURNAL, UPDATE_DIRECTORY, UPDATE_LOCK,
                          UPDATE_COMMITTED, UPDATE_CLEAN, *temporary]
    git = plan["git"]
    if git.get("paths") != expected_git_paths or git.get("status") not in {"not-a-git-worktree", "already-covered", "append"}:
        raise ValueError("Unexpected journal Git plan")
    if not isinstance(payload["git"], dict) or set(payload["git"]) != {"old", "new"}:
        raise ValueError("Invalid journal Git preimages")
    if git["status"] == "append":
        from .project_git import _anchored_rule, _git_path
        common = _git_path(project, detect_environment(), "--git-common-dir")
        actual = _git_path(project, detect_environment(), "--git-path info/exclude")
        if actual != common / "info" / "exclude" or git.get("exclude") != str(actual):
            raise ValueError("Journal Git exclusion path is not the project Git path")
        rules = git.get("rules")
        if not isinstance(rules, list) or len(set(rules)) != len(rules) or any(rule not in {_anchored_rule(path) for path in expected_git_paths} for rule in rules):
            raise ValueError("Journal contains unexpected Git exclusion rules")
        old_git = None if payload["git"]["old"] is None else decode(payload["git"]["old"])
        if (_sha(old_git) if old_git is not None else None) != git.get("exclude_sha256"):
            raise ValueError("Journal Git preimage digest mismatch")
        base = old_git or b""
        newline = b"\r\n" if b"\r\n" in base else b"\n"
        if base and not base.endswith(b"\n"):
            base += newline
        expected_git = base + newline.join(os.fsencode(item) for item in ["# AI Agent Fabric project installation", *rules]) + newline
        if decode(payload["git"]["new"]) != expected_git:
            raise ValueError("Journal Git replacement is not the reviewed append")
    elif payload["git"] != {"old": None, "new": None}:
        raise ValueError("Unexpected Git preimages without an append")
    return old_records, new_records, files


def _publish_journal(project: Path, payload: dict[str, Any]) -> None:
    """Create a durable journal before switching any owned project file."""
    journal = project / UPDATE_JOURNAL
    _check_path(journal.parent, owned=True)
    _check_case_alias(journal)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(journal, flags, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(_json_bytes(payload))
        stream.flush()
        os.fsync(stream.fileno())
    _sync_directory(journal.parent)


def _load_journal(project: Path) -> dict[str, Any]:
    path = project / UPDATE_JOURNAL
    if not stat.S_ISREG(_check_path(path, owned=True).st_mode):
        raise ValueError("Project update journal must be an owned ordinary file")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("Project update journal is incomplete; manual inspection is required") from error
    if not isinstance(data, dict):
        raise ValueError("Invalid project update journal")
    return data


def _assert_journal(project: Path, expected: bytes) -> None:
    path = project / UPDATE_JOURNAL
    _check_path(path, owned=True)
    if path.read_bytes() != expected:
        raise ValueError("Project update journal changed during the operation")


def _capture_path(path: Path) -> dict[str, Any] | None:
    if not os.path.lexists(path):
        return None
    _check_path(path.parent, owned=True)
    info = path.lstat()
    if hasattr(os, "geteuid") and info.st_uid != os.geteuid():
        raise ValueError(f"Recovery path ownership conflict: {path}")
    result = {"device": info.st_dev, "inode": info.st_ino, "mode": info.st_mode}
    if stat.S_ISLNK(info.st_mode) and not getattr(path, "is_junction", lambda: False)():
        result.update({"kind": "link", "target": os.readlink(path).replace("\\", "/")})
    elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
        result.update({"kind": "file", "sha256": _sha(path.read_bytes())})
    elif stat.S_ISDIR(info.st_mode) and not getattr(info, "st_file_attributes", 0) & 0x400:
        result["kind"] = "directory"
    else:
        raise ValueError(f"Unsupported recovery path type: {path}")
    return result


def project_recovery_preview(target: str | Path, source_root: str | Path) -> dict[str, Any]:
    """Read-only recovery snapshot; does not open or repair SQLite."""
    project = checked_directory(target, owned=True)
    source = checked_directory(source_root)
    _observe_lock(project)
    journal_path = project / UPDATE_JOURNAL
    if not os.path.lexists(journal_path):
        return _orphan_cleanup_preview(project, source)
    payload = _load_journal(project)
    old_records, new_records, files = _validate_journal(project, source, payload)
    journal_bytes = journal_path.read_bytes()
    plan = payload["plan"]
    paths = set(old_records) | set(plan["temporary_paths"]) | {UPDATE_DIRECTORY, UPDATE_COMMITTED, UPDATE_CLEAN}
    paths.update(link["path"] for link in plan["adapter"]["old_links"])
    old_root = f"{RUNTIME_DIRECTORY}/releases/{plan['from_release']}"
    new_root = f"{RUNTIME_DIRECTORY}/releases/{plan['to_release']}"
    paths.update((old_root, new_root))
    for root in (project / old_root, project / new_root, project / UPDATE_DIRECTORY):
        if os.path.lexists(root):
            if not stat.S_ISDIR(_check_path(root, owned=True).st_mode):
                raise ValueError(f"Recovery tree root is invalid: {root}")
            paths.update(item.relative_to(project).as_posix() for item in root.rglob("*"))
    observed = {name: _capture_path(project / name) for name in sorted(paths)}
    for name in old_records:
        _record_state(project, name, old_records[name], new_records[name])
    for name, status in ((UPDATE_COMMITTED, "committed"), (UPDATE_CLEAN, "clean")):
        path = project / name
        if os.path.lexists(path):
            expected = _json_bytes({"schema_version": 1, "journal_sha256": _sha(journal_bytes), "status": status})
            alternate = _json_bytes({"schema_version": 1, "journal_sha256": _sha(journal_bytes), "status": "rollback-clean"})
            if not stat.S_ISREG(_check_path(path, owned=True).st_mode) or (path.read_bytes() != expected and not (name == UPDATE_CLEAN and path.read_bytes() == alternate)):
                raise ValueError(f"Recovery marker conflict: {name}")
    git = plan["git"]
    git_state = None
    if git["status"] == "append":
        from .project_git import _exclude_bytes
        path = Path(git["exclude"])
        data = _exclude_bytes(path)
        old = None if payload["git"]["old"] is None else base64.b64decode(payload["git"]["old"], validate=True)
        new = base64.b64decode(payload["git"]["new"], validate=True)
        if data not in (old, new):
            raise ValueError("Git exclusions changed outside the pending update")
        if os.path.lexists(path.with_name("exclude.lock")):
            raise ValueError("Git exclusion lock requires manual inspection")
        git_state = _sha(data) if data is not None else None
    result = {
        "schema_version": 1, "mode": "project-runtime-recovery", "project_root": str(project),
        "source_root": str(source), "journal_sha256": _sha(journal_bytes),
        "source_sha256": plan["source_sha256"], "observed": observed, "git_sha256": git_state,
        "memory": _recovery_memory_snapshot(project), "offline_required": True,
        "offline_notice": plan["offline_notice"],
        "recovery_limit": "Conflicts or incomplete ownership evidence require manual inspection; no old database is restored.",
    }
    result["preview_sha256"] = _digest(result)
    return result


def _orphan_cleanup_preview(project: Path, source: Path) -> dict[str, Any]:
    """Inspect markers left after a durable clean state and journal removal."""
    if not distribution._source_owns_installer(source):
        raise ValueError("Use a trusted source runner for marker cleanup")
    clean = project / UPDATE_CLEAN
    if not os.path.lexists(clean) or os.path.lexists(project / UPDATE_DIRECTORY):
        raise ValueError("No complete cleanup marker; manual inspection is required")
    if not stat.S_ISREG(_check_path(clean, owned=True).st_mode):
        raise ValueError("Invalid cleanup marker")
    clean_bytes = clean.read_bytes()
    try:
        record = json.loads(clean_bytes.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("Incomplete cleanup marker") from error
    from .project_install import DIGEST_PATTERN
    if (not isinstance(record, dict) or set(record) != {"schema_version", "journal_sha256", "status"} or
            record["schema_version"] != 1 or record["status"] not in {"clean", "rollback-clean"} or
            not isinstance(record["journal_sha256"], str) or not DIGEST_PATTERN.fullmatch(record["journal_sha256"]) or
            clean_bytes != _json_bytes(record)):
        raise ValueError("Invalid cleanup marker")
    committed = project / UPDATE_COMMITTED
    committed_bytes = None
    if os.path.lexists(committed):
        if record["status"] != "clean" or not stat.S_ISREG(_check_path(committed, owned=True).st_mode):
            raise ValueError("Unexpected committed marker")
        committed_bytes = committed.read_bytes()
        if committed_bytes != _json_bytes({"schema_version": 1, "journal_sha256": record["journal_sha256"], "status": "committed"}):
            raise ValueError("Committed marker does not match cleanup marker")
    observe_runtime_git_ownership(project)
    adapter = codex_project_status(project)
    if adapter["file_installation"] in {"incomplete", "invalid"}:
        raise ValueError("Project adapter requires inspection before cleanup")
    result = {"schema_version": 1, "mode": "project-runtime-cleanup", "project_root": str(project),
              "source_root": str(source), "source_sha256": distribution.release_source_digest(source),
              "clean_sha256": _sha(clean_bytes), "committed_sha256": _sha(committed_bytes) if committed_bytes else None,
              "outcome": record["status"], "offline_required": True}
    result["preview_sha256"] = _digest(result)
    return result


def _cleanup_orphan_markers(project: Path, preview: dict[str, Any]) -> None:
    for name, key in ((UPDATE_COMMITTED, "committed_sha256"), (UPDATE_CLEAN, "clean_sha256")):
        path = project / name
        if preview[key] is None:
            if os.path.lexists(path):
                raise ValueError(f"Unexpected cleanup marker appeared: {name}")
            continue
        if not stat.S_ISREG(_check_path(path, owned=True).st_mode) or _sha(path.read_bytes()) != preview[key]:
            raise ValueError(f"Cleanup marker changed: {name}")
        path.unlink()
        _sync_directory(path.parent)


def _record_state(project: Path, name: str, old: bytes, new: bytes) -> str:
    path = project / name
    if not stat.S_ISREG(_check_path(path, owned=True).st_mode):
        raise ValueError(f"Owned record is not an ordinary file: {name}")
    data = path.read_bytes()
    if data == old:
        return "old"
    if data == new:
        return "new"
    raise ValueError(f"Owned record changed outside the journal: {name}")


def _stage_release(project: Path, plan: dict[str, Any], files: dict[str, bytes], journal: bytes) -> None:
    """Stage or resume exactly the journaled release without deleting conflicts."""
    prefix = f"{RUNTIME_DIRECTORY}/releases/{plan['to_release']}"
    root = project / prefix
    expected_files = set(files)
    expected_dirs = {name for name in plan["directories"] if name == prefix or name.startswith(prefix + "/")}
    if prefix not in expected_dirs or any(not name.startswith(prefix + "/") for name in expected_files):
        raise ValueError("Invalid staged release inventory")
    evidence_root = project / UPDATE_DIRECTORY
    if not os.path.lexists(evidence_root):
        _check_path(evidence_root.parent, owned=True)
        evidence_root.mkdir(mode=0o700)
        _sync_directory(evidence_root.parent)
    if not stat.S_ISDIR(_check_path(evidence_root, owned=True).st_mode):
        raise ValueError("Staging evidence is not an owned directory")
    evidence_names = {_sha(name.encode("utf-8")) + ".json" for name in files}
    for entry in evidence_root.iterdir():
        if entry.name not in evidence_names or not stat.S_ISREG(_check_path(entry, owned=True).st_mode):
            raise ValueError(f"Unexpected staging ownership evidence: {entry}")
    if os.path.lexists(root):
        if not stat.S_ISDIR(_check_path(root, owned=True).st_mode):
            raise ValueError("Staged release root is not an owned directory")
        for item in root.rglob("*"):
            name = item.relative_to(project).as_posix()
            info = _check_path(item, owned=True)
            if not ((name in expected_dirs and stat.S_ISDIR(info.st_mode)) or
                    (name in expected_files and stat.S_ISREG(info.st_mode))):
                raise ValueError(f"Unexpected staged release content: {name}")
    for name in sorted(expected_dirs, key=lambda value: (len(PurePosixPath(value).parts), value)):
        _assert_journal(project, journal)
        path = project / name
        if not os.path.lexists(path):
            _check_path(path.parent, owned=True)
            path.mkdir(mode=0o700)
            _sync_directory(path.parent)
        elif not stat.S_ISDIR(_check_path(path, owned=True).st_mode):
            raise ValueError(f"Staged directory conflict: {name}")
    for name, data in sorted(files.items()):
        _assert_journal(project, journal)
        path = project / name
        evidence = evidence_root / (_sha(name.encode("utf-8")) + ".json")
        _check_path(path.parent, owned=True)
        if not os.path.lexists(path):
            if os.path.lexists(evidence):
                raise ValueError(f"Staged file is missing despite ownership evidence: {name}")
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            descriptor = os.open(path, flags, 0o600)
            info = os.fstat(descriptor)
            if not info.st_ino:
                os.close(descriptor)
                raise ValueError(f"Staged filesystem does not expose file identity: {name}")
            existing = b""
            try:
                _sync_directory(path.parent)
            except BaseException:
                os.close(descriptor)
                raise
            record = {"schema_version": 1, "path": name, "device": info.st_dev, "inode": info.st_ino,
                      "sha256": _sha(data), "size": len(data)}
            evidence_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            try:
                with os.fdopen(os.open(evidence, evidence_flags, 0o600), "wb") as stream:
                    stream.write(_json_bytes(record))
                    stream.flush()
                    os.fsync(stream.fileno())
                _sync_directory(evidence_root)
            except BaseException:
                os.close(descriptor)
                raise
        else:
            info = _check_path(path, owned=True)
            if not stat.S_ISREG(info.st_mode) or not info.st_ino:
                raise ValueError(f"Staged file type conflict: {name}")
            if not os.path.lexists(evidence) or not stat.S_ISREG(_check_path(evidence, owned=True).st_mode):
                raise ValueError(f"Staged file lacks durable ownership evidence: {name}")
            try:
                record = json.loads(evidence.read_text(encoding="utf-8"))
            except (UnicodeError, json.JSONDecodeError) as error:
                raise ValueError(f"Incomplete staging ownership evidence: {name}") from error
            if record != {"schema_version": 1, "path": name, "device": info.st_dev, "inode": info.st_ino,
                          "sha256": _sha(data), "size": len(data)}:
                raise ValueError(f"Staged ownership identity changed: {name}")
            existing = path.read_bytes()
            if not data.startswith(existing):
                raise ValueError(f"Staged file content changed: {name}")
            if existing == data:
                continue
            descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0))
            if not os.path.samestat(info, os.fstat(descriptor)):
                os.close(descriptor)
                raise ValueError(f"Staged file identity changed while opening: {name}")
        with os.fdopen(descriptor, "ab") as stream:
            stream.write(data[len(existing):])
            stream.flush()
            os.fsync(stream.fileno())
        if path.read_bytes() != data:
            raise ValueError(f"Staged file verification failed: {name}")
        _sync_directory(path.parent)


def _switch_record(project: Path, name: str, old: bytes, new: bytes) -> None:
    state = _record_state(project, name, old, new)
    temporary = project / (name + ".fabric-update.tmp")
    if old == new or state == "new":
        if os.path.lexists(temporary):
            raise ValueError(f"Unexpected update temporary after replacement: {temporary}")
        return
    if not os.path.lexists(temporary):
        _replace_owned(project / name, old, new, temporary)
        return
    if not stat.S_ISREG(_check_path(temporary, owned=True).st_mode) or temporary.read_bytes() != new:
        raise ValueError(f"Update temporary changed or is incomplete: {temporary}")
    destination = project / name
    before = _check_path(destination, owned=True)
    if destination.read_bytes() != old or not os.path.samestat(before, destination.lstat()):
        raise ValueError(f"Owned record changed before resuming replacement: {name}")
    os.replace(temporary, destination)
    _sync_directory(destination.parent)


def _switch_link(project: Path, old: dict[str, str], new: dict[str, str]) -> None:
    from .codex_project import _observe_link
    if old["path"] != new["path"] or old["kind"] != new["kind"]:
        raise ValueError("Adapter link identity changed")
    path = project / old["path"]
    temp = project / (old["path"] + ".fabric-update.tmp")
    missing = not os.path.lexists(path)
    if missing:
        if not os.path.lexists(temp):
            raise ValueError(f"Adapter link and its journaled temporary are both missing: {path}")
        already_new = False
    else:
        try:
            _observe_link(project, new)
            already_new = True
        except (OSError, ValueError):
            _observe_link(project, old)
            already_new = False
    if already_new:
        if os.path.lexists(temp):
            raise ValueError(f"Unexpected adapter link temporary: {temp}")
        return
    _check_path(path.parent, owned=True)
    if not os.path.lexists(temp):
        os.symlink(new["target"].replace("/", os.sep), temp, target_is_directory=True)
    info = temp.lstat()
    if not stat.S_ISLNK(info.st_mode) or getattr(temp, "is_junction", lambda: False)() or os.readlink(temp).replace("\\", "/") != new["target"]:
        raise ValueError(f"Adapter link temporary changed: {temp}")
    if hasattr(os, "geteuid") and info.st_uid != os.geteuid():
        raise ValueError(f"Adapter link temporary ownership changed: {temp}")
    if not missing:
        _observe_link(project, old)
    try:
        os.replace(temp, path)
    except PermissionError:
        if os.name != "nt" or missing:
            raise
        # Windows may reject replacing a directory symlink. The journal and
        # verified temporary make the intermediate missing-link state recoverable.
        _observe_link(project, old)
        os.rmdir(path)
        _sync_directory(path.parent)
        os.replace(temp, path)
    _sync_directory(path.parent)
    _observe_link(project, new)


def _switch_git_exclusions(project: Path, payload: dict[str, Any], expected_journal: bytes) -> None:
    """Publish only the exact reviewed append; refuse other Git edits."""
    git = payload["plan"]["git"]
    if git["status"] != "append":
        return
    from .project_git import _exclude_bytes, _replace_excludes
    path = Path(git["exclude"])
    old = None if payload["git"]["old"] is None else base64.b64decode(payload["git"]["old"], validate=True)
    new = base64.b64decode(payload["git"]["new"], validate=True)
    current = _exclude_bytes(path)
    if current == new:
        return
    if current != old:
        raise ValueError("Git exclusions changed outside the project update")
    if os.path.lexists(path.with_name("exclude.lock")):
        raise ValueError("Git exclusion lock exists; inspect it without deleting user data")
    def verify() -> None:
        journal = project / UPDATE_JOURNAL
        _check_path(journal, owned=True)
        if journal.read_bytes() != expected_journal:
            raise ValueError("Project update journal changed during Git publication")
    _replace_excludes(path, old, new, verify)


def _write_marker(project: Path, name: str, journal: bytes, status: str) -> None:
    path = project / name
    content = _json_bytes({"schema_version": 1, "journal_sha256": _sha(journal), "status": status})
    if os.path.lexists(path):
        if not stat.S_ISREG(_check_path(path, owned=True).st_mode) or path.read_bytes() != content:
            raise ValueError(f"Update marker changed or is incomplete: {name}")
        return
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags, 0o600), "wb") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    _sync_directory(path.parent)


def _verify_transition(project: Path, payload: dict[str, Any], files: dict[str, bytes],
                       old_records: dict[str, bytes], new_records: dict[str, bytes]) -> None:
    """Verify the complete new side before committing or deleting old assets."""
    for name in old_records:
        if old_records[name] != new_records[name] and _record_state(project, name, old_records[name], new_records[name]) != "new":
            raise ValueError(f"Project record was not switched: {name}")
    for name, data in files.items():
        path = project / name
        if not stat.S_ISREG(_check_path(path, owned=True).st_mode) or path.read_bytes() != data:
            raise ValueError(f"New release does not match the journal: {name}")
    plan = payload["plan"]
    distribution._validate_installed_release(project / RUNTIME_DIRECTORY, plan["to_release"])
    load_project_installation(project)
    if plan["adapter"]["state"] == "installed" and codex_project_status(project)["file_installation"] != "installed":
        raise ValueError("Switched adapter is not observable")


def _assert_exclusion_retained(project: Path) -> None:
    """Fail closed if a second SQLite connection can read during cleanup."""
    try:
        with closing(sqlite3.connect((project / MEMORY_PATH).as_uri() + "?mode=ro", uri=True, timeout=0)) as probe:
            probe.execute("SELECT count(*) FROM sqlite_master").fetchone()
    except sqlite3.OperationalError as error:
        if "locked" in str(error).lower() or "busy" in str(error).lower():
            return
        raise ValueError("Cannot verify retained SQLite exclusion") from error
    raise ValueError("SQLite exclusion was not retained after commit")


def _cleanup_committed(project: Path, payload: dict[str, Any], files: dict[str, bytes],
                       old_records: dict[str, bytes], journal: bytes) -> None:
    """Idempotently remove only verified old release and staging evidence."""
    _require_offline(project, True)
    plan = payload["plan"]
    old_prefix = f"{RUNTIME_DIRECTORY}/releases/{plan['from_release']}"
    manifest_data = base64.b64decode(payload["old_manifest"], validate=True)
    manifest = json.loads(manifest_data.decode("utf-8"))
    old_files = {old_prefix + "/" + name: digest for name, digest in manifest["files"].items()}
    old_files[old_prefix + "/release-manifest.json"] = _sha(manifest_data)
    receipt = json.loads(old_records[PROJECT_RECEIPT].decode("utf-8"))
    old_dirs = {name for name in receipt["directories"] if name == old_prefix or name.startswith(old_prefix + "/")}
    root = project / old_prefix
    if os.path.lexists(root):
        _check_path(root, owned=True)
        for item in root.rglob("*"):
            relative = item.relative_to(project).as_posix()
            info = _check_path(item, owned=True)
            if not ((relative in old_dirs and stat.S_ISDIR(info.st_mode)) or
                    (relative in old_files and stat.S_ISREG(info.st_mode))):
                raise ValueError(f"Unexpected old release content during cleanup: {relative}")
        # Check all remaining files before deleting any, then recheck per deletion.
        for name, digest in old_files.items():
            path = project / name
            if os.path.lexists(path) and _sha(path.read_bytes()) != digest:
                raise ValueError(f"Old release file changed during cleanup: {name}")
        for name, digest in sorted(old_files.items()):
            _assert_journal(project, journal)
            path = project / name
            if os.path.lexists(path):
                info = _check_path(path, owned=True)
                if not stat.S_ISREG(info.st_mode) or _sha(path.read_bytes()) != digest:
                    raise ValueError(f"Old release file changed before deletion: {name}")
                path.unlink()
                _sync_directory(path.parent)
        for name in sorted(old_dirs, key=lambda item: (-len(PurePosixPath(item).parts), item)):
            _assert_journal(project, journal)
            path = project / name
            if os.path.lexists(path):
                if not stat.S_ISDIR(_check_path(path, owned=True).st_mode):
                    raise ValueError(f"Old release directory changed: {name}")
                path.rmdir()
                _sync_directory(path.parent)
    evidence_root = project / UPDATE_DIRECTORY
    if os.path.lexists(evidence_root):
        if not stat.S_ISDIR(_check_path(evidence_root, owned=True).st_mode):
            raise ValueError("Staging evidence directory changed")
        known = {_sha(name.encode("utf-8")) + ".json": name for name in files}
        observed = {}
        for entry in evidence_root.iterdir():
            entry_info = _check_path(entry, owned=True)
            if entry.name not in known or not stat.S_ISREG(entry_info.st_mode):
                raise ValueError(f"Unexpected staging evidence: {entry}")
            name = known[entry.name]
            path = project / name
            info = _check_path(path, owned=True)
            evidence_bytes = entry.read_bytes()
            record = json.loads(evidence_bytes.decode("utf-8"))
            if record != {"schema_version": 1, "path": name, "device": info.st_dev, "inode": info.st_ino,
                          "sha256": _sha(files[name]), "size": len(files[name])} or path.read_bytes() != files[name]:
                raise ValueError(f"Staging evidence or release file changed: {name}")
            observed[entry] = (entry_info, evidence_bytes)
        for entry, (entry_info, evidence_bytes) in observed.items():
            _assert_journal(project, journal)
            if not os.path.samestat(entry_info, _check_path(entry, owned=True)) or entry.read_bytes() != evidence_bytes:
                raise ValueError(f"Staging evidence changed before cleanup: {entry}")
            entry.unlink()
            _sync_directory(evidence_root)
        evidence_root.rmdir()
        _sync_directory(evidence_root.parent)
    for name in plan["temporary_paths"]:
        if os.path.lexists(project / name):
            raise ValueError(f"Unexpected temporary after commit: {name}")
    observe_runtime_git_ownership(project)
    if plan["adapter"]["state"] == "installed" and codex_project_status(project)["file_installation"] != "installed":
        raise ValueError("Updated adapter is not observable")
    git = project_git_plan(project, detect_environment(), plan["git"]["paths"], reserved=(RUNTIME_DIRECTORY,))
    expected_git = "not-a-git-worktree" if plan["git"]["status"] == "not-a-git-worktree" else "already-covered"
    if git["status"] != expected_git:
        raise ValueError("Project Git exclusions changed during update")
    _write_marker(project, UPDATE_CLEAN, journal, "clean")
    journal_path = project / UPDATE_JOURNAL
    _require_offline(project, True)
    _check_path(journal_path, owned=True)
    if journal_path.read_bytes() != journal:
        raise ValueError("Update journal changed before cleanup")
    # Keep the committed marker until the journal is gone. A crash cannot
    # make irreversible cleanup look like an uncommitted transaction.
    journal_path.unlink()
    _sync_directory(journal_path.parent)
    for name, status in ((UPDATE_COMMITTED, "committed"), (UPDATE_CLEAN, "clean")):
        path = project / name
        if os.path.lexists(path):
            expected = _json_bytes({"schema_version": 1, "journal_sha256": _sha(journal), "status": status})
            if not stat.S_ISREG(_check_path(path, owned=True).st_mode) or path.read_bytes() != expected:
                raise ValueError(f"Update marker changed before cleanup: {name}")
            path.unlink()
            _sync_directory(path.parent)


def _require_offline(project: Path, confirmed: bool) -> None:
    if not confirmed:
        raise ValueError("Confirm an offline maintenance window before applying or repairing")
    from .project_processes import active_project_processes
    active = active_project_processes(project)
    if active:
        raise ValueError(f"Observable Fabric launcher processes remain active: {active}")


def _run_forward(project: Path, source: Path, payload: dict[str, Any], journal: bytes,
                 connection: sqlite3.Connection, *, freshly_prepared: bool = False) -> None:
    """Resume forward from journaled pre/post database and owned file states."""
    from .memory import migrate_connection
    old_records, new_records, files = _validate_journal(project, source, payload)
    if (project / UPDATE_JOURNAL).read_bytes() != journal:
        raise ValueError("Update journal changed during recovery")
    _check_memory_integrity(connection)
    logical = _memory_logical_digest(connection)
    pre, post = payload["memory"]["pre_sha256"], payload["memory"]["post_sha256"]
    marker_present = os.path.lexists(project / UPDATE_COMMITTED) or os.path.lexists(project / UPDATE_CLEAN)
    if os.path.lexists(project / UPDATE_CLEAN) and (project / UPDATE_CLEAN).read_bytes() == _json_bytes({
        "schema_version": 1, "journal_sha256": _sha(journal), "status": "rollback-clean"
    }):
        raise ValueError("Rollback cleanup is pending; resume rollback instead of forward repair")
    already_committed = marker_present or (not freshly_prepared and pre != post and logical == post)
    if not freshly_prepared and pre == post and logical == post and not already_committed:
        try:
            _verify_transition(project, payload, files, old_records, new_records)
            already_committed = True
        except (OSError, ValueError):
            pass
    if already_committed:
        if logical != post:
            raise ValueError("Committed marker does not match the database post-state")
        _verify_transition(project, payload, files, old_records, new_records)
        connection.commit()
        _assert_exclusion_retained(project)
        if _memory_logical_digest(connection) != post:
            raise ValueError("Committed memory changed before cleanup")
        _write_marker(project, UPDATE_COMMITTED, journal, "committed")
        _cleanup_committed(project, payload, files, old_records, journal)
        return
    if logical == pre and pre != post:
        migrate_connection(connection, migration_timestamp=payload["memory"]["migration_timestamp"])
        _check_memory_integrity(connection)
        if _memory_logical_digest(connection) != post:
            raise ValueError("Memory migration does not match journaled post-state")
    elif logical != post:
        raise ValueError("Memory differs from both journaled pre-state and post-state")
    _switch_git_exclusions(project, payload, journal)
    _stage_release(project, payload["plan"], files, journal)
    _assert_journal(project, journal)
    _require_offline(project, True)
    _switch_record(project, LAUNCHER, old_records[LAUNCHER], new_records[LAUNCHER])
    for old, new in zip(payload["plan"]["adapter"]["old_links"], payload["plan"]["adapter"]["new_links"]):
        _assert_journal(project, journal)
        _switch_link(project, old, new)
    order = [".agent-fabric/fabric-binding.json", f"{RUNTIME_DIRECTORY}/installation.json"]
    if RECEIPT in old_records:
        order.append(RECEIPT)
    order.append(PROJECT_RECEIPT)
    for name in order:
        _assert_journal(project, journal)
        _switch_record(project, name, old_records[name], new_records[name])
    _verify_transition(project, payload, files, old_records, new_records)
    _require_offline(project, True)
    if (project / UPDATE_JOURNAL).read_bytes() != journal:
        raise ValueError("Update journal changed before memory commit")
    connection.commit()
    _assert_exclusion_retained(project)
    if _memory_logical_digest(connection) != post:
        raise ValueError("Committed memory does not match the journaled post-state")
    _write_marker(project, UPDATE_COMMITTED, journal, "committed")
    _cleanup_committed(project, payload, files, old_records, journal)


def update_project_only(target: str | Path, source_root: str | Path, *, expected_preview_sha256: str,
                        offline_confirmed: bool) -> dict[str, Any]:
    project = checked_directory(target, owned=True)
    source = checked_directory(source_root)
    preliminary = project_update_preview(project, source)
    if preliminary["preview_sha256"] != expected_preview_sha256:
        raise ValueError("Update preview changed; review a fresh preview")
    if not offline_confirmed:
        raise ValueError("Confirm an offline maintenance window before applying or repairing")
    with _exclusive_update_lock(project):
        plan = project_update_preview(project, source)
        if plan["preview_sha256"] != expected_preview_sha256:
            raise ValueError("Update preview changed; review a fresh preview")
        _require_offline(project, offline_confirmed)
        expected_memory = {key: plan["memory"][key] for key in ("schema_version", "journal_mode", "sha256")}
        with _exclusive_memory(project, expected_memory) as connection:
            _require_offline(project, offline_confirmed)
            payload, _ = _prepare_journal(project, source, plan, connection)
            _validate_journal(project, source, payload)
            _publish_journal(project, payload)
            journal = (project / UPDATE_JOURNAL).read_bytes()
            _run_forward(project, source, payload, journal, connection, freshly_prepared=True)
    return {"status": "updated", "from_release": plan["from_release"], "to_release": plan["to_release"],
            "desktop_discovery": "unverified", "claim_restore": "unverified"}


def repair_project_only(target: str | Path, source_root: str | Path, *, expected_preview_sha256: str,
                        offline_confirmed: bool) -> dict[str, Any]:
    project = checked_directory(target, owned=True)
    source = checked_directory(source_root)
    preliminary = project_recovery_preview(project, source)
    if preliminary["preview_sha256"] != expected_preview_sha256:
        raise ValueError("Recovery preview changed; review a fresh preview")
    if not offline_confirmed:
        raise ValueError("Confirm an offline maintenance window before applying or repairing")
    with _exclusive_update_lock(project):
        preview = project_recovery_preview(project, source)
        if preview["preview_sha256"] != expected_preview_sha256:
            raise ValueError("Recovery preview changed; review a fresh preview")
        _require_offline(project, offline_confirmed)
        if preview["mode"] == "project-runtime-cleanup":
            _cleanup_orphan_markers(project, preview)
            return {"status": "cleanup-complete", "outcome": preview["outcome"]}
        payload = _load_journal(project)
        journal = (project / UPDATE_JOURNAL).read_bytes()
        if _sha(journal) != preview["journal_sha256"]:
            raise ValueError("Recovery journal changed since preview")
        with _exclusive_recovery_memory(project, preview["memory"]) as connection:
            _require_offline(project, offline_confirmed)
            _run_forward(project, source, payload, journal, connection)
    return {"status": "repaired", "to_release": payload["plan"]["to_release"],
            "desktop_discovery": "unverified", "claim_restore": "unverified"}


def _remove_staged_for_rollback(project: Path, plan: dict[str, Any], files: dict[str, bytes], journal: bytes) -> None:
    prefix = f"{RUNTIME_DIRECTORY}/releases/{plan['to_release']}"
    root, evidence_root = project / prefix, project / UPDATE_DIRECTORY
    expected_dirs = {name for name in plan["directories"] if name == prefix or name.startswith(prefix + "/")}
    if os.path.lexists(root):
        _check_path(root, owned=True)
        for entry in root.rglob("*"):
            name = entry.relative_to(project).as_posix()
            info = _check_path(entry, owned=True)
            if not ((name in expected_dirs and stat.S_ISDIR(info.st_mode)) or (name in files and stat.S_ISREG(info.st_mode))):
                raise ValueError(f"Unexpected staged content during rollback: {name}")
    evidence_files = set()
    evidence_observed = {}
    for name, data in files.items():
        _assert_journal(project, journal)
        path = project / name
        evidence = evidence_root / (_sha(name.encode("utf-8")) + ".json")
        if not os.path.lexists(path):
            if os.path.lexists(evidence):
                _check_path(evidence, owned=True)
                evidence_bytes = evidence.read_bytes()
                record = json.loads(evidence_bytes.decode("utf-8"))
                if (set(record) != {"schema_version", "path", "device", "inode", "sha256", "size"} or
                        record["schema_version"] != 1 or record["path"] != name or record["sha256"] != _sha(data) or
                        record["size"] != len(data) or not isinstance(record["inode"], int) or not record["inode"]):
                    raise ValueError(f"Staging evidence for a removed file changed: {name}")
                evidence_files.add(evidence.name)
                evidence_observed[evidence.name] = evidence_bytes
            continue
        info = _check_path(path, owned=True)
        if not stat.S_ISREG(info.st_mode) or not os.path.lexists(evidence):
            raise ValueError(f"Cannot establish staged file ownership: {name}")
        _check_path(evidence, owned=True)
        evidence_bytes = evidence.read_bytes()
        record = json.loads(evidence_bytes.decode("utf-8"))
        if record != {"schema_version": 1, "path": name, "device": info.st_dev, "inode": info.st_ino,
                      "sha256": _sha(data), "size": len(data)} or not data.startswith(path.read_bytes()):
            raise ValueError(f"Staged file or ownership evidence changed: {name}")
        evidence_files.add(evidence.name)
        evidence_observed[evidence.name] = evidence_bytes
    if os.path.lexists(evidence_root):
        _check_path(evidence_root, owned=True)
        if {entry.name for entry in evidence_root.iterdir()} != evidence_files:
            raise ValueError("Unexpected staging evidence during rollback")
    for name, data in files.items():
        _assert_journal(project, journal)
        path = project / name
        evidence = evidence_root / (_sha(name.encode("utf-8")) + ".json")
        if os.path.lexists(evidence) and evidence.read_bytes() != evidence_observed.get(evidence.name):
            raise ValueError(f"Staging evidence changed before rollback cleanup: {name}")
        if os.path.lexists(path):
            info = _check_path(path, owned=True)
            record = json.loads(evidence.read_text(encoding="utf-8"))
            if record["device"] != info.st_dev or record["inode"] != info.st_ino or not data.startswith(path.read_bytes()):
                raise ValueError(f"Staged file changed before deletion: {name}")
            path.unlink()
            _sync_directory(path.parent)
        if os.path.lexists(evidence):
            _check_path(evidence, owned=True)
            evidence.unlink()
            _sync_directory(evidence_root)
    for name in sorted(expected_dirs, key=lambda item: (-len(PurePosixPath(item).parts), item)):
        _assert_journal(project, journal)
        path = project / name
        if os.path.lexists(path):
            _check_path(path, owned=True)
            path.rmdir()
            _sync_directory(path.parent)
    if os.path.lexists(evidence_root):
        evidence_root.rmdir()
        _sync_directory(evidence_root.parent)


def _verify_old_release_complete(project: Path, payload: dict[str, Any], old_records: dict[str, bytes]) -> None:
    """Require the entire verified rollback target before any rollback mutation."""
    prefix = f"{RUNTIME_DIRECTORY}/releases/{payload['plan']['from_release']}"
    root = project / prefix
    if not stat.S_ISDIR(_check_path(root, owned=True).st_mode):
        raise ValueError("Old release is unavailable; rollback refused")
    raw = base64.b64decode(payload["old_manifest"], validate=True)
    manifest = json.loads(raw.decode("utf-8"))
    expected_files = {prefix + "/" + name: digest for name, digest in manifest["files"].items()}
    expected_files[prefix + "/release-manifest.json"] = _sha(raw)
    receipt = json.loads(old_records[PROJECT_RECEIPT].decode("utf-8"))
    expected_dirs = {name for name in receipt["directories"] if name == prefix or name.startswith(prefix + "/")}
    observed_files, observed_dirs = set(), {prefix}
    for entry in root.rglob("*"):
        name = entry.relative_to(project).as_posix()
        info = _check_path(entry, owned=True)
        if stat.S_ISREG(info.st_mode):
            observed_files.add(name)
        elif stat.S_ISDIR(info.st_mode):
            observed_dirs.add(name)
        else:
            raise ValueError(f"Old release contains an unsupported path: {name}")
    if observed_files != set(expected_files) or observed_dirs != expected_dirs:
        raise ValueError("Old release inventory is incomplete or changed; rollback refused")
    for name, digest in expected_files.items():
        if _sha((project / name).read_bytes()) != digest:
            raise ValueError(f"Old release integrity changed; rollback refused: {name}")


def rollback_project_only(target: str | Path, source_root: str | Path, *, expected_preview_sha256: str,
                          offline_confirmed: bool) -> dict[str, Any]:
    project, source = checked_directory(target, owned=True), checked_directory(source_root)
    preliminary = project_recovery_preview(project, source)
    if preliminary["preview_sha256"] != expected_preview_sha256:
        raise ValueError("Recovery preview changed; review a fresh preview")
    if preliminary["mode"] == "project-runtime-cleanup":
        raise ValueError("The update has completed; use repair to finish marker cleanup")
    if not offline_confirmed:
        raise ValueError("Confirm an offline maintenance window before applying or repairing")
    with _exclusive_update_lock(project):
        preview = project_recovery_preview(project, source)
        if preview["preview_sha256"] != expected_preview_sha256:
            raise ValueError("Recovery preview changed; review a fresh preview")
        _require_offline(project, offline_confirmed)
        payload = _load_journal(project)
        journal = (project / UPDATE_JOURNAL).read_bytes()
        old, new, files = _validate_journal(project, source, payload)
        rollback_clean = _json_bytes({"schema_version": 1, "journal_sha256": _sha(journal), "status": "rollback-clean"})
        if (_sha(journal) != preview["journal_sha256"] or os.path.lexists(project / UPDATE_COMMITTED) or
                (os.path.lexists(project / UPDATE_CLEAN) and (project / UPDATE_CLEAN).read_bytes() != rollback_clean)):
            raise ValueError("Committed or changed update cannot be rolled back")
        with _exclusive_recovery_memory(project, preview["memory"]) as connection:
            _require_offline(project, offline_confirmed)
            if _memory_logical_digest(connection) != payload["memory"]["pre_sha256"]:
                raise ValueError("Memory no longer matches the pre-update state; use forward repair")
            _verify_old_release_complete(project, payload, old)
            _assert_journal(project, journal)
            for name in payload["plan"]["temporary_paths"]:
                _assert_journal(project, journal)
                temp = project / name
                if not os.path.lexists(temp):
                    continue
                destination = name.removesuffix(".fabric-update.tmp")
                link = next((item for item in payload["plan"]["adapter"]["new_links"] if item["path"] == destination), None)
                if link:
                    info = temp.lstat()
                    old_link = next(item for item in payload["plan"]["adapter"]["old_links"] if item["path"] == destination)
                    if (not stat.S_ISLNK(info.st_mode) or getattr(temp, "is_junction", lambda: False)() or
                            (hasattr(os, "geteuid") and info.st_uid != os.geteuid()) or
                            os.readlink(temp).replace("\\", "/") not in {link["target"], old_link["target"]}):
                        raise ValueError(f"Update temporary link changed: {name}")
                elif destination not in new or not stat.S_ISREG(_check_path(temp, owned=True).st_mode) or temp.read_bytes() not in (new[destination], old[destination]):
                    raise ValueError(f"Update temporary file changed or is incomplete: {name}")
                temp.unlink()
                _sync_directory(temp.parent)
            for name in reversed([LAUNCHER, ".agent-fabric/fabric-binding.json", f"{RUNTIME_DIRECTORY}/installation.json",
                                  *([RECEIPT] if RECEIPT in old else []), PROJECT_RECEIPT]):
                _assert_journal(project, journal)
                _switch_record(project, name, new[name], old[name])
            for old_link, new_link in zip(payload["plan"]["adapter"]["old_links"], payload["plan"]["adapter"]["new_links"]):
                _assert_journal(project, journal)
                path = project / old_link["path"]
                temp = project / (old_link["path"] + ".fabric-update.tmp")
                if not os.path.lexists(path):
                    os.symlink(old_link["target"].replace("/", os.sep), temp, target_is_directory=True)
                _switch_link(project, new_link, old_link)
            git = payload["plan"]["git"]
            if git["status"] == "append":
                from .project_git import _exclude_bytes, _replace_excludes
                path = Path(git["exclude"])
                before = None if payload["git"]["old"] is None else base64.b64decode(payload["git"]["old"], validate=True)
                after = base64.b64decode(payload["git"]["new"], validate=True)
                current = _exclude_bytes(path)
                if current == after:
                    _replace_excludes(path, after, before, lambda: _assert_journal(project, journal))
                elif current != before:
                    raise ValueError("Git exclusions changed outside the pending update")
            _remove_staged_for_rollback(project, payload["plan"], files, journal)
            observe_runtime_git_ownership(project)
            connection.commit()
            _assert_exclusion_retained(project)
            _write_marker(project, UPDATE_CLEAN, journal, "rollback-clean")
            clean = project / UPDATE_CLEAN
            journal_path = project / UPDATE_JOURNAL
            if journal_path.read_bytes() != journal:
                raise ValueError("Journal changed before rollback completion")
            journal_path.unlink()
            _sync_directory(journal_path.parent)
            if clean.read_bytes() != rollback_clean:
                raise ValueError("Rollback clean marker changed before removal")
            clean.unlink()
            _sync_directory(clean.parent)
    return {"status": "rolled-back", "release": payload["plan"]["from_release"]}
