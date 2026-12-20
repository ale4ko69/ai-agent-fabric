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
from .codex_project import AGENT_DIRECTORY, PERSONAS, PENDING, RECEIPT, _links, codex_project_status
from . import copilot_project
from .codex_journal import EVENTS as CODEX_EVENTS
from .environment import detect_environment
from .gates import default_gates
from .memory import MEMORY_SCHEMA_VERSION
from .project_git import MEMORY_PATH, MEMORY_SIDECARS, project_git_plan
from .project_install import (LAUNCHER, PROJECT_RECEIPT, PROJECT_RELEASE_EPOCH, RUNTIME_DIRECTORY,
    _check_case_alias, _check_path, _digest, _json_bytes, _launcher, _portable_component, _runtime_exclude_paths,
    _project_agent_assets, _snapshot, checked_directory, load_project_installation, observe_runtime_git_ownership)


UPDATE_JOURNAL = ".agent-fabric/project-update.json"
UPDATE_DIRECTORY = ".agent-fabric/project-update"
UPDATE_LOCK = ".agent-fabric/project-update.lock"
UPDATE_COMMITTED = ".agent-fabric/project-update-committed.json"
UPDATE_CLEAN = ".agent-fabric/project-update-clean.json"
UPDATE_AGENT_STAGE = ".agent-fabric/project-update-agent-stage-"
# Windows byte-range locks are mandatory even for other handles in this process.
# Lock well beyond the small ownership record so its bytes remain readable.
UPDATE_LOCK_OFFSET = 1 << 40


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _agent_update_stage_name(name: str) -> str:
    return UPDATE_AGENT_STAGE + _sha(name.encode("utf-8")) + ".json"


def _assert_agent_git_visibility(project: Path, backups: list[str]) -> None:
    """Reject Git-hidden user files and the exact backup names to be written."""
    from .project_git import _ignore_matches
    markers = (project / ".git", *(parent / ".git" for parent in project.parents))
    if not any(os.path.lexists(path) for path in markers):
        return
    managed = {f"{persona}.toml" for persona in PERSONAS.values()}
    agents = project / ".codex/agents"
    paths = list(backups)
    if os.path.lexists(agents) and stat.S_ISDIR(agents.lstat().st_mode) and not getattr(agents, "is_junction", lambda: False)():
        for item in agents.iterdir():
            if item.name not in managed and not item.name.endswith((".fabric-update.tmp", ".fabric-new")):
                paths.append(item.relative_to(project).as_posix())
    if not paths:
        return
    matches = _ignore_matches(project, detect_environment(), sorted(set(paths)))
    if any(pattern and not pattern.startswith("!") for _, pattern in matches.values()):
        raise ValueError("Git hides a user agent or required backup; owner reconciliation required")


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
    files.update(_project_agent_assets(files, prefix, profiles))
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


def _source_authority(project, source, official_stage):
    if official_stage is not None:
        from .official_stage import OfficialStage
        if type(official_stage) is not OfficialStage:
            raise ValueError("Expected a verified official acquisition descriptor")
        return official_stage.verify(project, source)
    if not distribution._source_owns_installer(source):
        raise ValueError("Use the source runner belonging to the selected trusted checkout")
    return None


def project_update_preview(target: str | Path, source_root: str | Path, *, official_stage=None) -> dict[str, Any]:
    """Read-only preview of the complete target ownership and target release."""
    project = checked_directory(target, owned=True)
    source = checked_directory(source_root)
    official = _source_authority(project, source, official_stage)
    reserved = (UPDATE_JOURNAL, UPDATE_DIRECTORY, UPDATE_COMMITTED, UPDATE_CLEAN, PENDING, CODEX_EVENTS, CODEX_MIGRATION)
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
    adapter_record = None
    agent_files = []
    if adapter_owned:
        _check_path(project / RECEIPT, owned=True)
        adapter_bytes = (project / RECEIPT).read_bytes()
        adapter_digest = _sha(adapter_bytes)
        adapter_record = json.loads(adapter_bytes.decode("utf-8"))
        if adapter_record["schema_version"] == 2:
            from .codex_files import observe_file, backup_name
            from .project_install import _managed_agent_conflict
            old_baselines = {entry["path"]: entry["sha256"] for entry in adapter_record["files"]}
            changes = {}
            old_agents = project / RUNTIME_DIRECTORY / "releases" / receipt["fabric_release"] / AGENT_DIRECTORY
            for name in sorted(f".codex/agents/{persona}.toml" for persona in PERSONAS.values()):
                path = project / name
                observed = observe_file(path)
                if name in old_baselines and observed is not None and observed["sha256"] != old_baselines[name]:
                    changes[name] = str(old_agents / path.name)
                    continue
                backup = backup_name(path).relative_to(project).as_posix() if observed is not None and observed["sha256"] != old_baselines.get(name) else None
                agent_files.append({"path": name, "old": observed, "backup": backup})
            if changes:
                raise _managed_agent_conflict("Codex", changes, receipt["fabric_release"])
            _assert_agent_git_visibility(project, [item["backup"] for item in agent_files if item["backup"]])
    version = distribution._source_version(source)
    distribution._validate_version(version)
    if not _portable_component(version) or version == receipt["fabric_release"]:
        raise ValueError("Target release must have a new portable version")
    _check_case_alias(project / RUNTIME_DIRECTORY / "releases" / version)
    if os.path.lexists(project / RUNTIME_DIRECTORY / "releases" / version):
        raise ValueError("Target release path already exists")
    source_digest = distribution.release_source_digest(source)
    files, directories, manifest_hash = _release_snapshot(project, source, version)
    if official is not None and (version != official["version"] or
            source_digest != official["source_sha256"] or
            manifest_hash != official["runtime_manifest_sha256"]):
        raise ValueError("Actual transaction snapshot differs from the verified official source or runtime manifest")
    old_binding = project / ".agent-fabric/fabric-binding.json"
    _check_path(old_binding, owned=True)
    binding = json.loads(old_binding.read_text(encoding="utf-8"))
    binding["fabric_release"] = version
    distribution.validate_project_binding(binding)
    memory = _memory_state(project)
    old_manifest = distribution._validate_installed_release(project / RUNTIME_DIRECTORY, receipt["fabric_release"])
    copilot_receipt = project / copilot_project.RECEIPT
    _check_case_alias(copilot_receipt)
    copilot_hashes = {}
    if os.path.lexists(copilot_receipt):
        copilot = copilot_project.copilot_project_preview(project)
        if "copilot" not in distribution.binding_clients(binding) or copilot["status"] != "installed":
            raise ValueError("Copilot adapter binding and installation must agree before updating")
        expected = copilot_project.installation_record(receipt["fabric_release"], old_manifest["files"])
        copilot_hashes = {copilot_project.RECEIPT: _sha(copilot_receipt.read_bytes()), **expected["files"]}
        for origin in copilot_project.agent_paths().values():
            if f"{RUNTIME_DIRECTORY}/releases/{version}/{origin}" not in files:
                raise ValueError(f"Target release is missing a managed Copilot agent: {origin}")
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
        record_paths.extend(link["path"] for link in adapter_record["links"])
        record_paths.extend(entry["path"] for entry in agent_files)
    record_paths.extend(copilot_hashes)
    temporary_paths = [name + ".fabric-update.tmp" for name in record_paths]
    agent_stage_paths = [_agent_update_stage_name(item["path"]) for item in agent_files]
    for name in agent_stage_paths:
        _check_case_alias(project / name)
        if os.path.lexists(project / name):
            raise ValueError(f"Update staging evidence path already exists: {name}")
    for relative in temporary_paths:
        _check_case_alias(project / relative)
        if os.path.lexists(project / relative):
            raise ValueError(f"Update temporary path already exists: {relative}")
    planned_paths = [*_runtime_exclude_paths(files), UPDATE_JOURNAL, UPDATE_DIRECTORY, UPDATE_LOCK,
                     UPDATE_COMMITTED, UPDATE_CLEAN, *temporary_paths, *agent_stage_paths]
    git = project_git_plan(project, environment, planned_paths, reserved=(RUNTIME_DIRECTORY,), allow_shared=True)
    stat = project.stat()
    plan = {
        "schema_version": 1, "project_root": str(project), "source_root": str(source),
        "target_identity": {"device": stat.st_dev, "inode": stat.st_ino, "mode": stat.st_mode,
                            "owner": getattr(stat, "st_uid", 0)},
        "from_release": receipt["fabric_release"], "to_release": version,
        **({"official_release": official} if official is not None else {}),
        "source_sha256": source_digest, "manifest_sha256": manifest_hash,
        "old_hashes": old_hashes, "binding_sha256": _sha(old_binding.read_bytes()),
        "adapter": {"state": adapter["file_installation"], "receipt_sha256": adapter_digest,
                    "old_links": adapter_record["links"] if adapter_owned else [],
                    "new_links": (_links(version)[1:] if adapter_owned and adapter_record["schema_version"] == 2 else _links(version)) if adapter_owned else [],
                    **({"agent_files": agent_files} if adapter_owned and adapter_record["schema_version"] == 2 else {})},
        **({"copilot_hashes": copilot_hashes} if copilot_hashes else {}),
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
        if adapter["schema_version"] == 2:
            prefix = f"{RUNTIME_DIRECTORY}/releases/{plan['to_release']}/{AGENT_DIRECTORY}"
            updated = []
            for entry in plan["adapter"]["agent_files"]:
                name = entry["path"]
                data = release_files[f"{prefix}/{PurePosixPath(name).name}"]
                updated.append({"path": name, "sha256": _sha(data)})
                result[name] = data
            adapter["files"] = updated
        validate_codex_project_installation(adapter)
        result[RECEIPT] = _json_bytes(adapter)
    if plan.get("copilot_hashes"):
        prefix = f"{RUNTIME_DIRECTORY}/releases/{plan['to_release']}"
        agents = copilot_project.agent_paths()
        result.update({dest: release_files[f"{prefix}/{origin}"] for dest, origin in agents.items()})
        result[copilot_project.RECEIPT] = _json_bytes(copilot_project.installation_record(
            plan["to_release"], {origin: _sha(result[dest]) for dest, origin in agents.items()},
        ))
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
        observation = next((item["old"] for item in plan["adapter"].get("agent_files", []) if item["path"] == name), "not-agent")
        if observation is None:
            if os.path.lexists(path):
                raise ValueError(f"Missing agent appeared before journal preparation: {name}")
            old = None
        else:
            _check_path(path, owned=True)
            old = path.read_bytes()
        expected = plan["binding_sha256"] if name == ".agent-fabric/fabric-binding.json" else (
            plan["adapter"]["receipt_sha256"] if name == RECEIPT else
            plan.get("copilot_hashes", {}).get(name, plan["old_hashes"].get(name))
        )
        if expected is None and isinstance(observation, dict):
            expected = observation["sha256"]
        if (None if old is None else _sha(old)) != expected:
            raise ValueError(f"Owned record changed before journal preparation: {name}")
        records[name] = {"old": None if old is None else base64.b64encode(old).decode("ascii"),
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


def _validate_journal(project: Path, source: Path, payload: dict[str, Any], *, official_stage=None) -> tuple[dict[str, bytes], dict[str, bytes], dict[str, bytes]]:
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
    if (_source_authority(project, source, official_stage) != plan.get("official_release")
            or (official_stage is not None and official_stage.receipt != digest)
            or distribution.release_source_digest(source) != plan.get("source_sha256")):
        raise ValueError("Journal requires its original trusted source snapshot")
    old_version, new_version = plan["from_release"], plan["to_release"]
    for version in (old_version, new_version):
        if not isinstance(version, str) or not _portable_component(version):
            raise ValueError("Invalid journal release identity")
        distribution._validate_version(version)
    if old_version == new_version or distribution._source_version(source) != new_version:
        raise ValueError("Journal release identity mismatch")
    files, directories, manifest_hash = _release_snapshot(project, source, new_version)
    if official_stage is not None:
        official = plan["official_release"]
        if (new_version != official["version"] or plan["source_sha256"] != official["source_sha256"]
                or manifest_hash != official["runtime_manifest_sha256"]):
            raise ValueError("Journal snapshot differs from the verified official source or runtime manifest")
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
    agents = adapter.get("agent_files")
    v2 = has_adapter and agents is not None
    expected_old_links = (_links(old_version)[1:] if v2 else _links(old_version)) if has_adapter else []
    expected_new_links = (_links(new_version)[1:] if v2 else _links(new_version)) if has_adapter else []
    if adapter["state"] not in {"installed", "absent", "unmanaged"} or adapter["old_links"] != expected_old_links or adapter["new_links"] != expected_new_links:
        raise ValueError("Invalid journal adapter inventory")
    if v2:
        canonical = {f".codex/agents/{persona}.toml" for persona in PERSONAS.values()}
        if not isinstance(agents, list) or len(agents) != len(canonical) or {entry.get("path") for entry in agents} != canonical:
            raise ValueError("Invalid agent update inventory")
        for entry in agents:
            if set(entry) != {"path", "old", "backup"} or (entry["old"] is not None and (not isinstance(entry["old"], dict) or set(entry["old"]) != {"device", "inode", "mode", "size", "sha256"})):
                raise ValueError("Invalid agent observation")
            backup = entry["backup"]
            if backup is not None and (not isinstance(backup, str) or not backup.startswith(entry["path"] + ".user-backup.") or not backup.removeprefix(entry["path"] + ".user-backup.").isdigit()):
                raise ValueError("Invalid agent backup path")
    expected_paths = {PROJECT_RECEIPT, ".agent-fabric/fabric-binding.json", f"{RUNTIME_DIRECTORY}/installation.json", LAUNCHER}
    if has_adapter:
        expected_paths.add(RECEIPT)
        if v2:
            expected_paths.update(entry["path"] for entry in agents)
    copilot_hashes = plan.get("copilot_hashes", {})
    copilot_paths = [copilot_project.RECEIPT, *copilot_project.agent_paths()] if copilot_hashes else []
    if not isinstance(copilot_hashes, dict) or set(copilot_hashes) != set(copilot_paths):
        raise ValueError("Invalid journal Copilot adapter inventory")
    expected_paths.update(copilot_paths)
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
        old_records[name], new_records[name] = (None if pair["old"] is None else decode(pair["old"])), decode(pair["new"])
        expected = plan["binding_sha256"] if name == ".agent-fabric/fabric-binding.json" else (
            adapter["receipt_sha256"] if name == RECEIPT else
            copilot_hashes.get(name, plan["old_hashes"].get(name)))
        if expected is None and v2:
            expected = next((item["old"]["sha256"] for item in agents if item["path"] == name and item["old"] is not None), None)
        if (None if old_records[name] is None else _sha(old_records[name])) != expected:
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
        if v2:
            baselines = {entry["path"]: entry["sha256"] for entry in old_adapter["files"]}
            if not set(baselines).issubset({entry["path"] for entry in agents}):
                raise ValueError("Agent inventory does not match the ownership receipt")
            for entry in agents:
                if (entry["backup"] is not None) != (entry["old"] is not None and entry["old"]["sha256"] != baselines.get(entry["path"])):
                    raise ValueError("Agent backup requirement does not match baseline")
    if copilot_paths:
        expected = copilot_project.installation_record(old_version, manifest["files"])
        old_binding = json.loads(old_records[copilot_project.BINDING])
        if ("copilot" not in distribution.binding_clients(old_binding)
                or old_records[copilot_project.RECEIPT] is None
                or json.loads(old_records[copilot_project.RECEIPT]) != expected
                or {name: copilot_hashes[name] for name in expected["files"]} != expected["files"]):
            raise ValueError("Old Copilot adapter does not match its release manifest")
    temporary = [name + ".fabric-update.tmp" for name in [PROJECT_RECEIPT,
        ".agent-fabric/fabric-binding.json", f"{RUNTIME_DIRECTORY}/installation.json", LAUNCHER,
        *([RECEIPT, *(link["path"] for link in expected_old_links), *([entry["path"] for entry in agents] if v2 else [])] if has_adapter else []),
        *copilot_paths]]
    if plan.get("temporary_paths") != temporary:
        raise ValueError("Unexpected journal temporary paths")
    expected_git_paths = [*_runtime_exclude_paths(files), UPDATE_JOURNAL, UPDATE_DIRECTORY, UPDATE_LOCK,
                          UPDATE_COMMITTED, UPDATE_CLEAN, *temporary,
                          *([_agent_update_stage_name(entry["path"]) for entry in agents] if v2 else [])]
    git = plan["git"]
    if git.get("paths") != expected_git_paths or git.get("status") not in {"not-a-git-worktree", "already-covered", "append"}:
        raise ValueError("Unexpected journal Git plan")
    shared = git.get("shared_worktrees")
    if shared is not None:
        if (git["status"] != "append" or not isinstance(shared, dict)
                or set(shared) != {"pre", "post", "future_paths_affected"}
                or shared["future_paths_affected"] is not True
                or not isinstance(shared["pre"], dict) or not isinstance(shared["post"], dict)
                or set(shared["pre"]) != {"roots", "siblings"}
                or set(shared["post"]) != {"roots", "siblings"}
                or shared["pre"]["roots"] != shared["post"]["roots"]):
            raise ValueError("Invalid shared-worktree journal evidence")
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


def _capture_path(path: Path, *, journaled_pair: Path | None = None) -> dict[str, Any] | None:
    if not os.path.lexists(path):
        return None
    _check_path(path.parent, owned=True)
    info = path.lstat()
    if hasattr(os, "geteuid") and info.st_uid != os.geteuid():
        raise ValueError(f"Recovery path ownership conflict: {path}")
    result = {"device": info.st_dev, "inode": info.st_ino, "mode": info.st_mode}
    if stat.S_ISLNK(info.st_mode) and not getattr(path, "is_junction", lambda: False)():
        result.update({"kind": "link", "target": os.readlink(path).replace("\\", "/")})
    elif stat.S_ISREG(info.st_mode) and (info.st_nlink == 1 or (
            info.st_nlink == 2 and journaled_pair is not None and os.path.lexists(journaled_pair)
            and stat.S_ISREG(journaled_pair.lstat().st_mode)
            and os.path.samestat(info, journaled_pair.lstat()))):
        result.update({"kind": "file", "sha256": _sha(path.read_bytes())})
    elif stat.S_ISDIR(info.st_mode) and not getattr(info, "st_file_attributes", 0) & 0x400:
        result["kind"] = "directory"
    else:
        raise ValueError(f"Unsupported recovery path type: {path}")
    return result


def official_recovery_receipt(project: Path) -> str:
    """Identify the original selection; this is not yet proof of journal authority."""
    if os.path.lexists(project / UPDATE_JOURNAL):
        record = _load_journal(project)["plan"]
        if record.get("official_release") is not None:
            return record["preview_sha256"]
    elif os.path.lexists(project / UPDATE_CLEAN):
        clean = project / UPDATE_CLEAN
        if stat.S_ISREG(_check_path(clean, owned=True).st_mode):
            record = json.loads(clean.read_bytes())
            if "official_receipt" in record:
                return record["official_receipt"]
    raise ValueError("No official recovery receipt found; use the original trusted --source for a local update")


def official_recovery_selection(project: Path) -> tuple[str, dict, str | None, Path, bytes]:
    """Read untrusted selection hints; recovery validation remains authoritative."""
    path = project / (UPDATE_JOURNAL if os.path.lexists(project / UPDATE_JOURNAL) else UPDATE_CLEAN)
    if not stat.S_ISREG(_check_path(path, owned=True).st_mode):
        raise ValueError("Recovery selection must be an owned ordinary file")
    raw = path.read_bytes()
    data = json.loads(raw)
    if path.name == Path(UPDATE_JOURNAL).name:
        plan = data["plan"]
        return plan["preview_sha256"], plan["official_release"], plan["source_root"], path, raw
    return data["official_receipt"], data["official_release"], None, path, raw


def project_recovery_preview(target: str | Path, source_root: str | Path, *, official_stage=None) -> dict[str, Any]:
    """Read-only recovery snapshot; does not open or repair SQLite."""
    project = checked_directory(target, owned=True)
    source = checked_directory(source_root)
    _observe_lock(project)
    journal_path = project / UPDATE_JOURNAL
    if not os.path.lexists(journal_path):
        return _orphan_cleanup_preview(project, source, official_stage=official_stage)
    payload = _load_journal(project)
    old_records, new_records, files = _validate_journal(project, source, payload, official_stage=official_stage)
    journal_bytes = journal_path.read_bytes()
    plan = payload["plan"]
    paths = set(old_records) | set(plan["temporary_paths"]) | {UPDATE_DIRECTORY, UPDATE_COMMITTED, UPDATE_CLEAN}
    paths.update(link["path"] for link in plan["adapter"]["old_links"])
    paths.update(item["backup"] for item in plan["adapter"].get("agent_files", []) if item["backup"])
    paths.update(_agent_update_stage_name(item["path"]) for item in plan["adapter"].get("agent_files", []))
    old_root = f"{RUNTIME_DIRECTORY}/releases/{plan['from_release']}"
    new_root = f"{RUNTIME_DIRECTORY}/releases/{plan['to_release']}"
    paths.update((old_root, new_root))
    for root in (project / old_root, project / new_root, project / UPDATE_DIRECTORY):
        if os.path.lexists(root):
            if not stat.S_ISDIR(_check_path(root, owned=True).st_mode):
                raise ValueError(f"Recovery tree root is invalid: {root}")
            paths.update(item.relative_to(project).as_posix() for item in root.rglob("*"))
    pairs = {}
    for entry in plan["adapter"].get("agent_files", []):
        if entry["old"] is None:
            name = entry["path"]
            pairs[name] = name + ".fabric-update.tmp"
            pairs[pairs[name]] = name
    observed = {name: _capture_path(project / name, journaled_pair=(project / pairs[name]) if name in pairs else None) for name in sorted(paths)}
    for name in old_records:
        _record_state(project, name, old_records[name], new_records[name])
    for name, status in ((UPDATE_COMMITTED, "committed"), (UPDATE_CLEAN, "clean")):
        path = project / name
        if os.path.lexists(path):
            expected = _marker_bytes(journal_bytes, status)
            alternate = _marker_bytes(journal_bytes, "rollback-clean")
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
        **({"official_release": plan["official_release"]} if official_stage is not None else {}),
        "memory": _recovery_memory_snapshot(project), "offline_required": True,
        "offline_notice": plan["offline_notice"],
        "recovery_limit": "Conflicts or incomplete ownership evidence require manual inspection; no old database is restored.",
    }
    result["preview_sha256"] = _digest(result)
    return result


def _orphan_cleanup_preview(project: Path, source: Path, *, official_stage=None) -> dict[str, Any]:
    """Inspect markers left after a durable clean state and journal removal."""
    official = _source_authority(project, source, official_stage)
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
    extra = {"official_receipt", "official_release"} if official is not None else set()
    if (not isinstance(record, dict) or set(record) != {"schema_version", "journal_sha256", "status"} | extra or
            record["schema_version"] != 1 or record["status"] not in {"clean", "rollback-clean"} or
            (official is not None and (record["official_release"] != official or
                                       record["official_receipt"] != official_stage.receipt)) or
            not isinstance(record["journal_sha256"], str) or not DIGEST_PATTERN.fullmatch(record["journal_sha256"]) or
            clean_bytes != _json_bytes(record)):
        raise ValueError("Invalid cleanup marker")
    committed = project / UPDATE_COMMITTED
    committed_bytes = None
    if os.path.lexists(committed):
        if record["status"] != "clean" or not stat.S_ISREG(_check_path(committed, owned=True).st_mode):
            raise ValueError("Unexpected committed marker")
        committed_bytes = committed.read_bytes()
        if committed_bytes != _json_bytes({**record, "status": "committed"}):
            raise ValueError("Committed marker does not match cleanup marker")
    observe_runtime_git_ownership(project)
    adapter = codex_project_status(project)
    if adapter["file_installation"] in {"incomplete", "invalid"}:
        raise ValueError("Project adapter requires inspection before cleanup")
    result = {"schema_version": 1, "mode": "project-runtime-cleanup", "project_root": str(project),
              "source_root": str(source), "source_sha256": distribution.release_source_digest(source),
              **({key: record[key] for key in extra}),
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


def _record_state(project: Path, name: str, old: bytes | None, new: bytes | None) -> str:
    path = project / name
    if not os.path.lexists(path):
        if old is None:
            return "old"
        if new is None:
            return "new"
        raise ValueError(f"Owned record disappeared: {name}")
    temporary = project / (name + ".fabric-update.tmp")
    info = path.lstat()
    if old is None and stat.S_ISREG(info.st_mode) and info.st_nlink == 2 and os.path.lexists(temporary):
        sibling = temporary.lstat()
        if stat.S_ISREG(sibling.st_mode) and os.path.samestat(info, sibling) and path.read_bytes() == new:
            return "new"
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


def _agent_update_staged(project: Path, name: str, data: bytes) -> dict[str, Any]:
    from .codex_files import observe_file, stage_file
    from .project_install import _write_new
    journal = project / UPDATE_JOURNAL
    _check_path(journal, owned=True)
    journal_bytes = journal.read_bytes()
    temporary = project / (name + ".fabric-update.tmp")
    marker = project / _agent_update_stage_name(name)
    if not os.path.lexists(marker):
        if os.path.lexists(temporary):
            raise ValueError(f"Unproven agent update staging file: {temporary}")
        stage_file(temporary, data)
        info = observe_file(temporary)
        _write_new(project, _agent_update_stage_name(name), _json_bytes({
            "schema_version": 1, "journal_sha256": _sha(journal_bytes), "path": name, "staged": info,
        }))
    _check_path(marker, owned=True)
    evidence = json.loads(marker.read_text(encoding="utf-8"))
    if (set(evidence) != {"schema_version", "journal_sha256", "path", "staged"} or
            evidence["schema_version"] != 1 or evidence["journal_sha256"] != _sha(journal_bytes) or
            evidence["path"] != name or not isinstance(evidence["staged"], dict) or
            evidence["staged"].get("sha256") != _sha(data)):
        raise ValueError("Invalid agent update staging evidence")
    return evidence["staged"]


def _clear_agent_update_stage(project: Path, name: str, staged: dict[str, Any]) -> None:
    marker = project / _agent_update_stage_name(name)
    if os.path.lexists(marker):
        _check_path(marker, owned=True)
        evidence = json.loads(marker.read_text(encoding="utf-8"))
        if evidence.get("staged") != staged:
            raise ValueError("Agent update staging evidence changed")
        marker.unlink()
        _sync_directory(marker.parent)


def _switch_record(project: Path, name: str, old: bytes | None, new: bytes | None) -> None:
    state = _record_state(project, name, old, new)
    temporary = project / (name + ".fabric-update.tmp")
    agent = name.startswith(".codex/agents/") and os.path.lexists(project / UPDATE_JOURNAL)
    marker = project / _agent_update_stage_name(name)
    if agent and state == "new" and new is not None and os.path.lexists(marker):
        staged = _agent_update_staged(project, name, new)
        info = (project / name).lstat()
        if (info.st_dev, info.st_ino) != (staged["device"], staged["inode"]) or _sha((project / name).read_bytes()) != staged["sha256"]:
            raise ValueError("Published agent identity changed")
        if os.path.lexists(temporary):
            if not os.path.samestat(info, temporary.lstat()):
                raise ValueError("Agent staging identity changed")
            temporary.unlink()
            _sync_directory(temporary.parent)
        _clear_agent_update_stage(project, name, staged)
        return
    if old == new or state == "new":
        if os.path.lexists(temporary):
            if old is None and state == "new":
                info = (project / name).lstat()
                candidate = temporary.lstat()
                if stat.S_ISREG(candidate.st_mode) and info.st_nlink == 2 and os.path.samestat(info, candidate) and temporary.read_bytes() == new:
                    temporary.unlink()
                    _sync_directory(temporary.parent)
                    return
            raise ValueError(f"Unexpected update temporary after replacement: {temporary}")
        return
    if old is None:
        if agent:
            staged = _agent_update_staged(project, name, new)
            from .codex_files import observe_file
            if observe_file(temporary) != staged:
                raise ValueError("Agent update staging identity changed")
            os.link(temporary, project / name)
            temporary.unlink()
            _sync_directory(temporary.parent)
            _clear_agent_update_stage(project, name, staged)
            return
        if not os.path.lexists(temporary):
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            with os.fdopen(os.open(temporary, flags, 0o600), "wb") as stream:
                stream.write(new)
                stream.flush()
                os.fsync(stream.fileno())
            _sync_directory(temporary.parent)
        if not stat.S_ISREG(_check_path(temporary, owned=True).st_mode) or temporary.read_bytes() != new:
            raise ValueError(f"Agent update temporary changed: {temporary}")
        os.link(temporary, project / name)
        temporary.unlink()
        _sync_directory(temporary.parent)
        return
    if new is None:
        from .codex_files import observe_file
        before = observe_file(project / name)
        if before is None or before["sha256"] != _sha(old):
            raise ValueError(f"Agent changed before rollback deletion: {name}")
        (project / name).unlink()
        _sync_directory((project / name).parent)
        return
    if agent:
        from .codex_files import observe_file
        before = observe_file(project / name)
        if before is None or before["sha256"] != _sha(old):
            raise ValueError("Agent changed before update")
        staged = _agent_update_staged(project, name, new)
        if observe_file(temporary) != staged or observe_file(project / name) != before:
            raise ValueError("Agent or its staging file changed before replacement")
        os.replace(temporary, project / name)
        _sync_directory(temporary.parent)
        _clear_agent_update_stage(project, name, staged)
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
    from .project_git import _exclude_bytes, _replace_excludes, _require_unshared_exclude, _shared_observation
    path = Path(git["exclude"])
    old = None if payload["git"]["old"] is None else base64.b64decode(payload["git"]["old"], validate=True)
    new = base64.b64decode(payload["git"]["new"], validate=True)
    current = _exclude_bytes(path)
    shared = git.get("shared_worktrees")
    def verify_worktrees(phase: str) -> None:
        environment = detect_environment()
        if shared is None:
            _require_unshared_exclude(project, environment)
        elif _shared_observation(project, environment, git["paths"], tuple(git.get("reserved", ()))) != shared[phase]:
            raise ValueError(f"Linked worktrees changed from the reviewed {phase} state")
    if current == new:
        verify_worktrees("post")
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
        verify_worktrees("pre")
    _replace_excludes(path, old, new, verify)
    verify_worktrees("post")


def _marker_bytes(journal: bytes, status: str) -> bytes:
    plan = json.loads(journal)["plan"]
    official = ({"official_receipt": plan["preview_sha256"], "official_release": plan["official_release"]}
                if "official_release" in plan else {})
    return _json_bytes({"schema_version": 1, "journal_sha256": _sha(journal), "status": status, **official})


def _write_marker(project: Path, name: str, journal: bytes, status: str) -> None:
    path = project / name
    content = _marker_bytes(journal, status)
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
    git = plan["git"]
    if git.get("shared_worktrees") is not None:
        from .project_git import _shared_observation
        if _shared_observation(project, detect_environment(), git["paths"], tuple(git.get("reserved", ()))) != git["shared_worktrees"]["post"]:
            raise ValueError("Linked worktrees changed before update verification")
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
    git = plan["git"]
    if git.get("shared_worktrees") is not None:
        from .project_git import _shared_observation
        if _shared_observation(project, detect_environment(), git["paths"], tuple(git.get("reserved", ()))) != git["shared_worktrees"]["post"]:
            raise ValueError("Linked worktrees changed before update cleanup")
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
            expected = _marker_bytes(journal, status)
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
                 connection: sqlite3.Connection, *, freshly_prepared: bool = False, official_stage=None) -> None:
    """Resume forward from journaled pre/post database and owned file states."""
    from .memory import migrate_connection
    old_records, new_records, files = _validate_journal(project, source, payload, official_stage=official_stage)
    if (project / UPDATE_JOURNAL).read_bytes() != journal:
        raise ValueError("Update journal changed during recovery")
    _check_memory_integrity(connection)
    logical = _memory_logical_digest(connection)
    pre, post = payload["memory"]["pre_sha256"], payload["memory"]["post_sha256"]
    marker_present = os.path.lexists(project / UPDATE_COMMITTED) or os.path.lexists(project / UPDATE_CLEAN)
    if os.path.lexists(project / UPDATE_CLEAN) and (project / UPDATE_CLEAN).read_bytes() == _marker_bytes(journal, "rollback-clean"):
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
    from .codex_files import observe_file, backup_file
    for entry in payload["plan"]["adapter"].get("agent_files", []):
        _assert_journal(project, journal)
        path = project / entry["path"]
        state = _record_state(project, entry["path"], old_records[entry["path"]], new_records[entry["path"]])
        if state == "old" and observe_file(path) != entry["old"]:
            raise ValueError(f"Agent identity changed since update preview: {path}")
        backup = project / entry["backup"] if entry["backup"] else None
        if backup is not None:
            _assert_agent_git_visibility(project, [entry["backup"]])
            observed_backup = observe_file(backup)
            if observed_backup is None:
                backup_file(path, entry["old"], backup)
            elif observed_backup["sha256"] != entry["old"]["sha256"]:
                raise ValueError(f"Agent backup changed: {backup}")
        _switch_record(project, entry["path"], old_records[entry["path"]], new_records[entry["path"]])
    for old, new in zip(payload["plan"]["adapter"]["old_links"], payload["plan"]["adapter"]["new_links"]):
        _assert_journal(project, journal)
        _switch_link(project, old, new)
    order = [".agent-fabric/fabric-binding.json", f"{RUNTIME_DIRECTORY}/installation.json"]
    if RECEIPT in old_records:
        order.append(RECEIPT)
    if copilot_project.RECEIPT in old_records:
        order.extend([*copilot_project.agent_paths(), copilot_project.RECEIPT])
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
                        offline_confirmed: bool, official_stage=None) -> dict[str, Any]:
    project = checked_directory(target, owned=True)
    source = checked_directory(source_root)
    preliminary = project_update_preview(project, source, official_stage=official_stage)
    if preliminary["preview_sha256"] != expected_preview_sha256:
        raise ValueError("Update preview changed; review a fresh preview")
    if not offline_confirmed:
        raise ValueError("Confirm an offline maintenance window before applying or repairing")
    with _exclusive_update_lock(project):
        plan = project_update_preview(project, source, official_stage=official_stage)
        if plan["preview_sha256"] != expected_preview_sha256:
            raise ValueError("Update preview changed; review a fresh preview")
        _require_offline(project, offline_confirmed)
        expected_memory = {key: plan["memory"][key] for key in ("schema_version", "journal_mode", "sha256")}
        with _exclusive_memory(project, expected_memory) as connection:
            _require_offline(project, offline_confirmed)
            payload, _ = _prepare_journal(project, source, plan, connection)
            _validate_journal(project, source, payload, official_stage=official_stage)
            _publish_journal(project, payload)
            journal = (project / UPDATE_JOURNAL).read_bytes()
            _run_forward(project, source, payload, journal, connection, freshly_prepared=True, official_stage=official_stage)
    return {"status": "updated", "from_release": plan["from_release"], "to_release": plan["to_release"],
            "desktop_discovery": "unverified", "claim_restore": "unverified"}


def repair_project_only(target: str | Path, source_root: str | Path, *, expected_preview_sha256: str,
                        offline_confirmed: bool, official_stage=None) -> dict[str, Any]:
    project = checked_directory(target, owned=True)
    source = checked_directory(source_root)
    preliminary = project_recovery_preview(project, source, official_stage=official_stage)
    if preliminary["preview_sha256"] != expected_preview_sha256:
        raise ValueError("Recovery preview changed; review a fresh preview")
    if not offline_confirmed:
        raise ValueError("Confirm an offline maintenance window before applying or repairing")
    with _exclusive_update_lock(project):
        preview = project_recovery_preview(project, source, official_stage=official_stage)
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
            _run_forward(project, source, payload, journal, connection, official_stage=official_stage)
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
                          offline_confirmed: bool, official_stage=None) -> dict[str, Any]:
    project, source = checked_directory(target, owned=True), checked_directory(source_root)
    preliminary = project_recovery_preview(project, source, official_stage=official_stage)
    if preliminary["preview_sha256"] != expected_preview_sha256:
        raise ValueError("Recovery preview changed; review a fresh preview")
    if preliminary["mode"] == "project-runtime-cleanup":
        raise ValueError("The update has completed; use repair to finish marker cleanup")
    if not offline_confirmed:
        raise ValueError("Confirm an offline maintenance window before applying or repairing")
    with _exclusive_update_lock(project):
        preview = project_recovery_preview(project, source, official_stage=official_stage)
        if preview["preview_sha256"] != expected_preview_sha256:
            raise ValueError("Recovery preview changed; review a fresh preview")
        _require_offline(project, offline_confirmed)
        payload = _load_journal(project)
        journal = (project / UPDATE_JOURNAL).read_bytes()
        old, new, files = _validate_journal(project, source, payload, official_stage=official_stage)
        rollback_clean = _marker_bytes(journal, "rollback-clean")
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
                agent_entry = next((item for item in payload["plan"]["adapter"].get("agent_files", []) if item["path"] == destination), None)
                if agent_entry is not None:
                    staged = _agent_update_staged(project, destination, new[destination])
                    info = temp.lstat()
                    if (not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != (staged["device"], staged["inode"]) or
                            _sha(temp.read_bytes()) != staged["sha256"]):
                        raise ValueError("Agent update staging identity changed")
                    temp.unlink()
                    _sync_directory(temp.parent)
                    _clear_agent_update_stage(project, destination, staged)
                    continue
                missing_agent = next((item for item in payload["plan"]["adapter"].get("agent_files", []) if item["path"] == destination and item["old"] is None), None)
                if missing_agent is not None and os.path.lexists(project / destination):
                    info, sibling = temp.lstat(), (project / destination).lstat()
                    if (stat.S_ISREG(info.st_mode) and info.st_nlink == 2 and os.path.samestat(info, sibling)
                            and temp.read_bytes() == new[destination]):
                        temp.unlink()
                        _sync_directory(temp.parent)
                        continue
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
            for entry in payload["plan"]["adapter"].get("agent_files", []):
                name = entry["path"]
                if os.path.lexists(project / _agent_update_stage_name(name)):
                    staged = _agent_update_staged(project, name, new[name])
                    info = (project / name).lstat()
                    if (info.st_dev, info.st_ino) != (staged["device"], staged["inode"]) or _sha((project / name).read_bytes()) != staged["sha256"]:
                        raise ValueError("Published agent identity changed before rollback")
                    _clear_agent_update_stage(project, name, staged)
            for name in reversed([LAUNCHER, *[entry["path"] for entry in payload["plan"]["adapter"].get("agent_files", [])], ".agent-fabric/fabric-binding.json", f"{RUNTIME_DIRECTORY}/installation.json",
                                  *([RECEIPT] if RECEIPT in old else []),
                                  *([*copilot_project.agent_paths(), copilot_project.RECEIPT] if copilot_project.RECEIPT in old else []),
                                  PROJECT_RECEIPT]):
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
                from .project_git import _exclude_bytes, _replace_excludes, _require_unshared_exclude, _shared_observation
                path = Path(git["exclude"])
                before = None if payload["git"]["old"] is None else base64.b64decode(payload["git"]["old"], validate=True)
                after = base64.b64decode(payload["git"]["new"], validate=True)
                current = _exclude_bytes(path)
                if current == after:
                    def verify_git_rollback() -> None:
                        _assert_journal(project, journal)
                        shared = git.get("shared_worktrees")
                        if shared is None:
                            _require_unshared_exclude(project, detect_environment())
                        elif _shared_observation(project, detect_environment(), git["paths"], tuple(git.get("reserved", ()))) != shared["post"]:
                            raise ValueError("Linked worktrees changed from the reviewed post state")
                    _replace_excludes(path, after, before, verify_git_rollback)
                    if git.get("shared_worktrees") is not None and _shared_observation(project, detect_environment(), git["paths"], tuple(git.get("reserved", ()))) != git["shared_worktrees"]["pre"]:
                        raise ValueError("Linked worktrees changed after Git rollback; retain the journal")
                elif current != before:
                    raise ValueError("Git exclusions changed outside the pending update")
                elif git.get("shared_worktrees") is not None and _shared_observation(project, detect_environment(), git["paths"], tuple(git.get("reserved", ()))) != git["shared_worktrees"]["pre"]:
                    raise ValueError("Linked worktrees changed from the reviewed pre state")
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


# A v1 adapter's directory link belongs to an immutable old release.  Its
# migration is a distinct, offline operation so the source runner can first
# upgrade an old pinned launcher without asking that launcher to run new code.
CODEX_MIGRATION = ".agent-fabric/codex-migration.json"
CODEX_OLD_LINK = ".codex/agents.fabric-legacy"
CODEX_MIGRATION_STAGE = ".agent-fabric/codex-migration-stage-"


def _migration_stage_name(name: str) -> str:
    return CODEX_MIGRATION_STAGE + PurePosixPath(name).stem + ".json"


def _migration_stage(project: Path, name: str, data: bytes, journal: bytes) -> dict[str, Any]:
    """Record a staged file identity before publishing it; refuse unproven files."""
    from .codex_files import observe_file, stage_file
    from .project_install import _write_new
    path = project / name
    temporary = path.with_name(path.name + ".fabric-new")
    marker = project / _migration_stage_name(name)
    if not os.path.lexists(marker):
        if os.path.lexists(temporary):
            raise ValueError(f"Unproven migration staging file: {temporary}")
        stage_file(temporary, data)
        info = observe_file(temporary)
        _write_new(project, _migration_stage_name(name), _json_bytes({
            "schema_version": 1, "journal_sha256": _sha(journal), "path": name, "staged": info,
        }))
    _check_path(marker, owned=True)
    evidence = json.loads(marker.read_text(encoding="utf-8"))
    if (set(evidence) != {"schema_version", "journal_sha256", "path", "staged"} or
            evidence["schema_version"] != 1 or evidence["journal_sha256"] != _sha(journal) or
            evidence["path"] != name or not isinstance(evidence["staged"], dict) or
            evidence["staged"].get("sha256") != _sha(data)):
        raise ValueError(f"Invalid migration staging evidence: {marker}")
    return evidence["staged"]


def _reject_ambiguous_ignore_wildcards(data: bytes) -> None:
    """Future user basenames are unconstrained; wildcard ignores are ambiguous."""
    for line in data.splitlines():
        rule = line.strip()
        if (rule and not rule.startswith((b"#", b"!")) and
                any(character in rule for character in (b"*", b"?", b"["))):
            raise ValueError("Ambiguous wildcard Git ignore; owner reconciliation required")


def _legacy_exclude_replacement(data: bytes) -> bytes:
    """Never infer legacy exclusion ownership from a marker or matching text.

    V1 receipts did not record Git-rule ownership. An owner must reconcile an
    existing broad rule explicitly before a mixed directory can be migrated.
    """
    if any(line.rstrip(b"\r\n") == b"/.codex/agents" for line in data.splitlines(keepends=True)):
        raise ValueError("Legacy broad Git exclusion has no proven ownership; owner reconciliation required before migration")
    _reject_ambiguous_ignore_wildcards(data)
    return data


def _legacy_nested_git_ignores(project: Path, environment: Any, release: Path) -> bool:
    """Probe nested ignores in a disposable directory, never through the link.

    The temporary directory is not a Git worktree registration and does not
    create a branch or modify target Git state. The original Git metadata and
    applicable per-directory ignore files are used for the actual Git check.
    """
    import tempfile
    from .project_git import _git, _git_path
    git_dir = _git_path(project, environment, "--git-dir")
    configured = _git(project, environment, "config", "--path", "--get", "core.excludesfile", allowed=(0, 1)).strip()
    if configured:
        global_excludes = Path(os.fsdecode(configured)).expanduser()
        if not global_excludes.is_absolute():
            global_excludes = project / global_excludes
    else:
        config_root = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
        global_excludes = config_root / "git/ignore"
    if os.path.lexists(global_excludes):
        info = _check_path(global_excludes, owned=True)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Global Git excludes are not an ordinary file")
        _reject_ambiguous_ignore_wildcards(global_excludes.read_bytes())
    # Backup names are generated as `.user-backup.<number>`; probe real
    # candidate names rather than a synthetic suffix that misses numeric globs.
    # Arbitrary future user names cannot be exhaustively proven visible here.
    probes = [".codex/agents/fabric-user-visibility-probe.toml",
              *[f".codex/agents/{persona}.toml.user-backup.{number}"
                for persona in sorted(PERSONAS.values()) for number in (1, 2, 10, 100)]]
    with tempfile.TemporaryDirectory(prefix="fabric-ignore-probe-") as directory:
        shadow = Path(directory)
        (shadow / ".codex/agents").mkdir(parents=True)
        for source, destination in ((project / ".gitignore", shadow / ".gitignore"),
                                    (project / ".codex/.gitignore", shadow / ".codex/.gitignore"),
                                    (release / ".gitignore", shadow / ".codex/agents/.gitignore")):
            if os.path.lexists(source):
                info = _check_path(source, owned=True)
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError(f"Git ignore source is not an ordinary file: {source}")
                data = source.read_bytes()
                _reject_ambiguous_ignore_wildcards(data)
                destination.write_bytes(data)
        payload = b"".join(os.fsencode(name) + b"\0" for name in probes)
        output = _git(project, environment, "--git-dir", str(git_dir), "--work-tree", str(shadow),
                      "check-ignore", "--stdin", "-z", "-v", "--no-index", "--non-matching",
                      data=payload, allowed=(0, 1))
        fields = output.split(b"\0")
        if len(fields) != 4 * len(probes) + 1 or fields[-1]:
            raise ValueError("Git returned incomplete nested ignore observations")
        for offset, probe in zip(range(0, len(probes) * 4, 4), probes):
            _, _, pattern, path = map(os.fsdecode, fields[offset:offset + 4])
            if path != probe:
                raise ValueError("Git returned an unexpected nested ignore path")
            if pattern and not pattern.startswith("!"):
                return True
    return False


def _release_persona_names(release: Path) -> set[str]:
    """Accept only the known current or pre-Daedalus release inventory."""
    names = {path.name for path in release.iterdir()}
    current = {f"{name}.toml" for name in PERSONAS.values()}
    if names not in (current, current - {"daedalus.toml"}):
        raise ValueError("Pinned release has an unexpected agent inventory")
    for name in names:
        if not stat.S_ISREG(_check_path(release / name, owned=True).st_mode):
            raise ValueError("Pinned persona must be an ordinary file")
    return names


def project_codex_migration_preview(target: str | Path) -> dict[str, Any]:
    """Preview a verified legacy adapter conversion; do not follow foreign links."""
    from .codex_project import _runtime, _observe_link, validate_codex_project_installation
    project, runtime, manifest_hash = _runtime(target)
    if any(os.path.lexists(project / name) for name in (PENDING, CODEX_EVENTS, UPDATE_JOURNAL, UPDATE_DIRECTORY, UPDATE_COMMITTED, UPDATE_CLEAN)):
        raise ValueError("Another project operation requires recovery before Codex migration")
    if os.path.lexists(project / CODEX_MIGRATION):
        raise ValueError("A Codex migration is pending; use recovery")
    if os.path.lexists(project / CODEX_OLD_LINK):
        raise ValueError("Legacy link staging path is occupied")
    for persona in PERSONAS.values():
        if os.path.lexists(project / _migration_stage_name(f".codex/agents/{persona}.toml")):
            raise ValueError("Legacy migration staging evidence is already occupied")
    _check_path(project / RECEIPT, owned=True)
    raw = (project / RECEIPT).read_bytes()
    record = json.loads(raw.decode("utf-8"))
    validate_codex_project_installation(record)
    if record["schema_version"] != 1 or record["project_root"] != str(project) or record["fabric_release"] != runtime["fabric_release"] or record["release_manifest_sha256"] != manifest_hash:
        raise ValueError("Only an intact, bound v1 adapter can be migrated")
    for link in record["links"]:
        _observe_link(project, link)
    agents = project / ".codex/agents"
    release = project / RUNTIME_DIRECTORY / "releases" / runtime["fabric_release"] / AGENT_DIRECTORY
    persona_names = _release_persona_names(release)
    if {p.name for p in agents.iterdir()} != persona_names:
        raise ValueError("Legacy agent directory has unexpected content")
    # Only the old adapter's identifiable Fabric block may be rewritten.
    environment = detect_environment()
    git = project_git_plan(project, environment, [RECEIPT])
    git_change = None
    if git["status"] != "not-a-git-worktree":
        from .project_git import _exclude_bytes, _ignore_matches
        # Git rejects probes below the legacy directory symlink; observe the
        # link path itself without following it.
        matches = _ignore_matches(project, environment, [".codex/agents"])
        if any(pattern and not pattern.startswith("!") for _, pattern in matches.values()):
            raise ValueError("Git rules hide other agents or backups; owner reconciliation required before migration")
        release = project / RUNTIME_DIRECTORY / "releases" / runtime["fabric_release"] / AGENT_DIRECTORY
        if _legacy_nested_git_ignores(project, environment, release):
            raise ValueError("Git rules hide other agents or backups; owner reconciliation required before migration")
        data = _exclude_bytes(Path(git["exclude"])) or b""
        replacement_git = _legacy_exclude_replacement(data)
        if replacement_git != data:
            from .project_git import _git, _git_path
            git_dir = _git_path(project, environment, "--git-dir")
            common = _git_path(project, environment, "--git-common-dir")
            worktrees = _git(project, environment, "worktree", "list", "--porcelain", "-z")
            if git_dir != common or sum(field.startswith(b"worktree ") for field in worktrees.split(b"\0")) != 1:
                raise ValueError("Cannot migrate Git exclusions shared by linked worktrees")
            git_change = {"path": git["exclude"], "old": base64.b64encode(data).decode("ascii"),
                          "new": base64.b64encode(replacement_git).decode("ascii")}
    files = []
    release = project / RUNTIME_DIRECTORY / "releases" / runtime["fabric_release"] / AGENT_DIRECTORY
    for name in sorted(persona_names):
        path = release / name
        _check_path(path, owned=True)
        files.append({"path": f".codex/agents/{name}", "sha256": _sha(path.read_bytes())})
    directories = sorted(set(record["directories"]) | {".codex/agents"})
    replacement = dict(record, schema_version=2, directories=directories, links=record["links"][1:], files=files)
    validate_codex_project_installation(replacement)
    plan = {"schema_version": 1, "mode": "codex-v1-migration", "project_root": str(project),
            "fabric_release": runtime["fabric_release"], "manifest_sha256": manifest_hash,
            "old_receipt_sha256": _sha(raw), "old_receipt": base64.b64encode(raw).decode("ascii"),
            "new_receipt": replacement, "old_link": record["links"][0],
            "git": git, "git_change": git_change, "offline_required": True}
    plan["preview_sha256"] = _digest(plan)
    return plan


def migrate_project_codex(target: str | Path, *, expected_preview_sha256: str, offline_confirmed: bool) -> dict[str, Any]:
    plan = project_codex_migration_preview(target)
    if plan["preview_sha256"] != expected_preview_sha256:
        raise ValueError("Codex migration preview changed")
    project = Path(plan["project_root"])
    _require_offline(project, offline_confirmed)
    with _exclusive_update_lock(project):
        if project_codex_migration_preview(project)["preview_sha256"] != expected_preview_sha256:
            raise ValueError("Codex migration preview changed")
        from .project_install import _write_new
        _write_new(project, CODEX_MIGRATION, _json_bytes(plan))
        return project_codex_migration_recover(project, offline_confirmed=offline_confirmed, _lock_held=True)


def project_codex_migration_recovery_preview(target: str | Path) -> dict[str, Any]:
    """Capture migration recovery evidence without changing any project file."""
    project = checked_directory(target, owned=True)
    journal = project / CODEX_MIGRATION
    _check_path(journal, owned=True)
    raw = journal.read_bytes()
    plan = json.loads(raw.decode("utf-8"))
    if plan.get("mode") != "codex-v1-migration" or plan.get("project_root") != str(project) or plan.get("preview_sha256") != _digest({k: v for k, v in plan.items() if k != "preview_sha256"}):
        raise ValueError("Invalid Codex migration journal")
    paths = [RECEIPT, RECEIPT + ".fabric-migration.tmp", ".codex/agents", CODEX_OLD_LINK]
    paths.extend(_migration_stage_name(f".codex/agents/{name}.toml") for name in PERSONAS.values())
    agents = project / ".codex/agents"
    if os.path.lexists(agents) and stat.S_ISDIR(agents.lstat().st_mode) and not getattr(agents, "is_junction", lambda: False)():
        paths.extend(path.relative_to(project).as_posix() for path in agents.iterdir())
    pairs = {}
    for persona in PERSONAS.values():
        name = f".codex/agents/{persona}.toml"
        pairs[name] = name + ".fabric-new"
        pairs[pairs[name]] = name
    observed = {name: _capture_path(project / name, journaled_pair=(project / pairs[name]) if name in pairs else None) for name in sorted(paths)}
    rollback_backups = []
    if os.path.lexists(agents) and stat.S_ISDIR(agents.lstat().st_mode) and not getattr(agents, "is_junction", lambda: False)():
        from .codex_files import backup_name
        baseline = {item["path"]: item["sha256"] for item in plan.get("new_receipt", {}).get("files", [])}
        allowed = {f".codex/agents/{name}.toml" for name in PERSONAS.values()}
        if set(baseline) not in (allowed, allowed - {".codex/agents/daedalus.toml"}):
            raise ValueError("Invalid migration agent inventory")
        for name, digest in sorted(baseline.items()):
            state = observed.get(name)
            if state and state.get("kind") == "file" and state.get("sha256") != digest:
                backup = backup_name(project / ".codex" / PurePosixPath(name).name)
                rollback_backups.append({"path": name, "backup": backup.relative_to(project).as_posix()})
    git_hash = None
    if plan.get("git_change"):
        from .project_git import _exclude_bytes, _git_path
        actual = _git_path(project, detect_environment(), "--git-path info/exclude")
        if plan["git_change"]["path"] != str(actual):
            raise ValueError("Codex migration Git path changed")
        data = _exclude_bytes(actual)
        git_hash = _sha(data) if data is not None else None
    preview = {"schema_version": 1, "mode": "codex-v1-migration-recovery", "project_root": str(project),
               "journal_sha256": _sha(raw), "observed": observed, "git_sha256": git_hash,
               "rollback_backups": rollback_backups, "offline_required": True}
    preview["preview_sha256"] = _digest(preview)
    return preview


def project_codex_migration_recover(target: str | Path, *, offline_confirmed: bool,
                                    expected_preview_sha256: str | None = None, _lock_held: bool = False) -> dict[str, Any]:
    """Resume only journaled conversion states, refusing any intervening edits."""
    from .codex_project import _runtime, _observe_link, validate_codex_project_installation
    from .codex_files import observe_file, publish_file
    project = checked_directory(target, owned=True)
    _require_offline(project, offline_confirmed)
    if not _lock_held:
        if project_codex_migration_recovery_preview(project)["preview_sha256"] != expected_preview_sha256:
            raise ValueError("Codex migration recovery preview changed")
        with _exclusive_update_lock(project):
            if project_codex_migration_recovery_preview(project)["preview_sha256"] != expected_preview_sha256:
                raise ValueError("Codex migration recovery preview changed")
            return project_codex_migration_recover(project, offline_confirmed=offline_confirmed, _lock_held=True)
    journal = project / CODEX_MIGRATION
    _check_path(journal, owned=True)
    journal_bytes = journal.read_bytes()
    plan = json.loads(journal_bytes.decode("utf-8"))
    if plan.get("mode") != "codex-v1-migration" or plan.get("project_root") != str(project) or plan.get("preview_sha256") != _digest({k: v for k, v in plan.items() if k != "preview_sha256"}):
        raise ValueError("Invalid Codex migration journal")
    _, runtime, manifest_hash = _runtime(project)
    if plan["fabric_release"] != runtime["fabric_release"] or plan["manifest_sha256"] != manifest_hash:
        raise ValueError("Pinned release changed during migration")
    old = base64.b64decode(plan["old_receipt"], validate=True)
    if _sha(old) != plan["old_receipt_sha256"]:
        raise ValueError("Legacy receipt preimage changed")
    original = json.loads(old.decode("utf-8"))
    validate_codex_project_installation(original)
    replacement = plan["new_receipt"]
    validate_codex_project_installation(replacement)
    if original["schema_version"] != 1 or replacement["schema_version"] != 2 or original["project_root"] != str(project) or original["fabric_release"] != runtime["fabric_release"] or plan["old_link"] != original["links"][0] or replacement["links"] != original["links"][1:]:
        raise ValueError("Codex migration journal ownership mismatch")
    old_link = dict(plan["old_link"], path=CODEX_OLD_LINK)
    agents = project / ".codex/agents"
    saved = project / CODEX_OLD_LINK
    receipt = project / RECEIPT
    current = receipt.read_bytes()
    new = _json_bytes(replacement)
    if current not in (old, new):
        raise ValueError("Codex receipt changed during migration")
    release = project / RUNTIME_DIRECTORY / "releases" / runtime["fabric_release"] / AGENT_DIRECTORY
    expected = {f".codex/agents/{name}": _sha((release / name).read_bytes()) for name in _release_persona_names(release)}
    if {item["path"]: item["sha256"] for item in replacement["files"]} != expected:
        raise ValueError("Codex migration files differ from release")
    expected_record = dict(original, schema_version=2,
                           directories=sorted(set(original["directories"]) | {".codex/agents"}),
                           links=original["links"][1:], files=replacement["files"])
    if replacement != expected_record:
        raise ValueError("Codex migration receipt claims unexpected ownership")
    change = plan.get("git_change")
    if change is not None:
        from .project_git import _exclude_bytes, _git_path, _replace_excludes
        actual = _git_path(project, detect_environment(), "--git-path info/exclude")
        common = _git_path(project, detect_environment(), "--git-common-dir")
        if set(change) != {"path", "old", "new"} or actual != common / "info" / "exclude" or change["path"] != str(actual):
            raise ValueError("Codex migration Git path changed")
        previous = base64.b64decode(change["old"], validate=True)
        updated = base64.b64decode(change["new"], validate=True)
        if _legacy_exclude_replacement(previous) != updated or previous == updated:
            raise ValueError("Codex migration Git replacement is invalid")
        observed_git = _exclude_bytes(actual)
        if observed_git == previous:
            def verify_journal() -> None:
                _check_path(journal, owned=True)
                if journal.read_bytes() != journal_bytes:
                    raise ValueError("Codex migration journal changed")
            _replace_excludes(actual, previous, updated, verify_journal)
        elif observed_git != updated:
            raise ValueError("Git exclusions changed during Codex migration")
    if not os.path.lexists(saved):
        if current == new and os.path.isdir(agents) and not agents.is_symlink():
            pass  # link cleanup completed before interruption
        else:
            _observe_link(project, plan["old_link"])
            os.rename(agents, saved)
            _sync_directory(agents.parent)
    if os.path.lexists(saved):
        _observe_link(project, old_link)
    if not os.path.lexists(agents):
        agents.mkdir(mode=0o700)
        _sync_directory(agents.parent)
    if not stat.S_ISDIR(_check_path(agents, owned=True).st_mode):
        raise ValueError("Agent migration directory is not ordinary")
    permitted = {Path(name).name for name in expected} | {Path(name).name + ".fabric-new" for name in expected}
    if any(p.name not in permitted for p in agents.iterdir()):
        raise ValueError("Unexpected file in migration directory")
    for name, digest in expected.items():
        path = project / name
        data = (release / path.name).read_bytes()
        temp = path.with_name(path.name + ".fabric-new")
        if os.path.lexists(path) and os.path.lexists(temp):
            staged = _migration_stage(project, name, data, journal_bytes)
            current_info, temp_info = path.lstat(), temp.lstat()
            if (not stat.S_ISREG(current_info.st_mode) or not stat.S_ISREG(temp_info.st_mode) or
                    current_info.st_nlink != 2 or not os.path.samestat(current_info, temp_info) or
                    (temp_info.st_dev, temp_info.st_ino) != (staged["device"], staged["inode"]) or
                    _sha(path.read_bytes()) != digest):
                raise ValueError(f"Migration publication evidence changed: {name}")
            temp.unlink()
            _sync_directory(temp.parent)
        observed = observe_file(path)
        if observed is None:
            staged = _migration_stage(project, name, data, journal_bytes)
            publish_file(path, None, data, staged=staged)
        elif observed["sha256"] != digest:
            raise ValueError(f"Agent changed during migration: {name}")
    if current == old:
        _replace_owned(receipt, old, new, receipt.with_name(receipt.name + ".fabric-migration.tmp"))
    for link in replacement["links"]:
        _observe_link(project, link)
    if os.path.lexists(saved):
        _observe_link(project, old_link)
        if os.name == "nt":
            os.rmdir(saved)
        else:
            saved.unlink()
        _sync_directory(saved.parent)
    if journal.read_bytes() != journal_bytes:
        raise ValueError("Codex migration journal changed")
    for name in expected:
        marker = project / _migration_stage_name(name)
        if os.path.lexists(marker):
            _migration_stage(project, name, (release / Path(name).name).read_bytes(), journal_bytes)
            marker.unlink()
            _sync_directory(marker.parent)
    journal.unlink()
    _sync_directory(journal.parent)
    return {"status": "migrated", "desktop_discovery": "unverified"}


def rollback_project_codex_migration(target: str | Path, *, expected_preview_sha256: str,
                                     offline_confirmed: bool) -> dict[str, Any]:
    """Reverse an interrupted migration when all generated files remain intact."""
    from .codex_project import _runtime, _observe_link, validate_codex_project_installation
    from .codex_files import observe_file
    project = checked_directory(target, owned=True)
    recovery = project_codex_migration_recovery_preview(project)
    if recovery["preview_sha256"] != expected_preview_sha256:
        raise ValueError("Codex migration recovery preview changed")
    _require_offline(project, offline_confirmed)
    created_backups = []
    with _exclusive_update_lock(project):
        if project_codex_migration_recovery_preview(project)["preview_sha256"] != expected_preview_sha256:
            raise ValueError("Codex migration recovery preview changed")
        journal = project / CODEX_MIGRATION
        raw = journal.read_bytes()
        plan = json.loads(raw.decode("utf-8"))
        _, runtime, manifest_hash = _runtime(project)
        if plan["fabric_release"] != runtime["fabric_release"] or plan["manifest_sha256"] != manifest_hash:
            raise ValueError("Pinned release changed during migration")
        old = base64.b64decode(plan["old_receipt"], validate=True)
        if _sha(old) != plan["old_receipt_sha256"]:
            raise ValueError("Legacy receipt preimage changed")
        original = json.loads(old.decode("utf-8"))
        validate_codex_project_installation(original)
        replacement = plan["new_receipt"]
        validate_codex_project_installation(replacement)
        release = project / RUNTIME_DIRECTORY / "releases" / runtime["fabric_release"] / AGENT_DIRECTORY
        expected = {f".codex/agents/{name}": _sha((release / name).read_bytes()) for name in _release_persona_names(release)}
        candidate = dict(original, schema_version=2, directories=sorted(set(original["directories"]) | {".codex/agents"}),
                         links=original["links"][1:], files=replacement["files"])
        if (original["schema_version"] != 1 or original["project_root"] != str(project) or
                original["fabric_release"] != runtime["fabric_release"] or plan["old_link"] != original["links"][0] or
                replacement != candidate or {x["path"]: x["sha256"] for x in replacement["files"]} != expected):
            raise ValueError("Invalid Codex migration ownership")
        receipt = project / RECEIPT
        current = receipt.read_bytes()
        new = _json_bytes(replacement)
        if current not in (old, new):
            raise ValueError("Codex receipt changed during migration")
        agents = project / ".codex/agents"
        saved = project / CODEX_OLD_LINK
        saved_link = dict(original["links"][0], path=CODEX_OLD_LINK)
        if os.path.lexists(saved):
            _observe_link(project, saved_link)
        else:
            _observe_link(project, original["links"][0])
        if os.path.lexists(saved) and os.path.lexists(agents):
            if not stat.S_ISDIR(_check_path(agents, owned=True).st_mode):
                raise ValueError("Migration directory is not ordinary")
            for name in expected:
                path = project / name
                temporary = path.with_name(path.name + ".fabric-new")
                if not os.path.lexists(temporary):
                    continue
                staged = _migration_stage(project, name, (release / path.name).read_bytes(), raw)
                info = temporary.lstat()
                if (not stat.S_ISREG(info.st_mode) or
                        (info.st_dev, info.st_ino) != (staged["device"], staged["inode"]) or
                        _sha(temporary.read_bytes()) != staged["sha256"]):
                    raise ValueError("Unproven migration staging file")
                if os.path.lexists(path) and not os.path.samestat(info, path.lstat()):
                    raise ValueError("Migration staged file no longer matches destination")
                temporary.unlink()
                _sync_directory(temporary.parent)
            observed = {}
            for path in agents.iterdir():
                name = path.relative_to(project).as_posix()
                if name not in expected:
                    raise ValueError("Unexpected migration file; manual inspection required")
                observation = observe_file(path)
                if observation is None:
                    raise ValueError("Migration file disappeared during rollback planning")
                observed[name] = observation
            for name, observation in observed.items():
                if journal.read_bytes() != raw or observe_file(project / name) != observation:
                    raise ValueError("Migration evidence changed before deletion")
                if observation["sha256"] != expected[name]:
                    backup_name = next((item["backup"] for item in recovery["rollback_backups"] if item["path"] == name), None)
                    if backup_name is None:
                        raise ValueError("Modified migration agent lacks a reviewed backup path")
                    source = project / name
                    backup = project / backup_name
                    _assert_agent_git_visibility(project, [backup_name])
                    with os.fdopen(os.open(source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)), "rb") as stream:
                        opened = os.fstat(stream.fileno())
                        if (opened.st_dev, opened.st_ino) != (observation["device"], observation["inode"]):
                            raise ValueError("Migration agent identity changed while backing up")
                        data = stream.read()
                    if _sha(data) != observation["sha256"] or observe_file(source) != observation:
                        raise ValueError("Migration agent changed while backing up")
                    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                    with os.fdopen(os.open(backup, flags, 0o600), "wb") as stream:
                        stream.write(data)
                        stream.flush()
                        os.fsync(stream.fileno())
                    _sync_directory(backup.parent)
                    if observe_file(backup)["sha256"] != observation["sha256"] or observe_file(source) != observation:
                        raise ValueError("Migration agent backup verification failed")
                    created_backups.append(backup_name)
                (project / name).unlink()
                _sync_directory((project / name).parent)
            agents.rmdir()
            _sync_directory(agents.parent)
        if os.path.lexists(saved):
            _observe_link(project, saved_link)
            if os.path.lexists(agents):
                raise ValueError("Legacy link destination became occupied")
            os.rename(saved, agents)
            _sync_directory(agents.parent)
        if current == new:
            _replace_owned(receipt, new, old, receipt.with_name(receipt.name + ".fabric-migration.tmp"))
        change = plan.get("git_change")
        if change:
            from .project_git import _exclude_bytes, _git_path, _replace_excludes
            actual = _git_path(project, detect_environment(), "--git-path info/exclude")
            common = _git_path(project, detect_environment(), "--git-common-dir")
            if actual != common / "info" / "exclude" or change.get("path") != str(actual):
                raise ValueError("Codex migration Git path changed")
            before = base64.b64decode(change["old"], validate=True)
            after = base64.b64decode(change["new"], validate=True)
            if _legacy_exclude_replacement(before) != after:
                raise ValueError("Codex migration Git replacement is invalid")
            observed_git = _exclude_bytes(actual)
            if observed_git == after:
                _replace_excludes(actual, after, before, lambda: _assert_migration_journal(journal, raw))
            elif observed_git != before:
                raise ValueError("Git exclusions changed during Codex migration")
        _assert_migration_journal(journal, raw)
        for name in expected:
            marker = project / _migration_stage_name(name)
            if os.path.lexists(marker):
                _migration_stage(project, name, (release / Path(name).name).read_bytes(), raw)
                marker.unlink()
                _sync_directory(marker.parent)
        journal.unlink()
        _sync_directory(journal.parent)
    return {"status": "rolled-back", "release": runtime["fabric_release"], "backups": created_backups}


def _assert_migration_journal(path: Path, expected: bytes) -> None:
    _check_path(path, owned=True)
    if path.read_bytes() != expected:
        raise ValueError("Codex migration journal changed")
