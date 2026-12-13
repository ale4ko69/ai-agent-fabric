"""Project-local Codex file coexistence operations."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
from typing import Any

from . import distribution
from .clients import detect_client
from .environment import detect_environment
from .project_git import _git, _git_path, apply_project_git_plan, project_git_plan
from .project_install import DIGEST_PATTERN, _check_path, _digest, _json_bytes, _write_new
from .codex_files import backup_file, backup_name, observe_file, publish_file, stage_file
from .codex_journal import EVENTS, Journal
from .codex_project import (AGENT_DIRECTORY, CODEX_REVISION, PENDING, PERSONAS, RECEIPT,
                            _case_conflict, _links, _observe_link, _runtime,
                            validate_codex_project_installation)


def install_preview(target: str | Path) -> dict[str, Any]:
    project, runtime, manifest_hash = _runtime(target)
    if os.path.lexists(project / ".agent-fabric/codex-migration.json"):
        raise ValueError("An incomplete Codex migration requires recovery")
    distribution.require_bound_project(project, Path(runtime["fabric_home"]))
    environment = detect_environment()
    directories: list[str] = []
    observed_dirs: dict[str, Any] = {}
    for relative in (".codex", ".codex/agents", ".agents", ".agents/skills"):
        path = project / relative
        if path.parent.exists():
            _check_path(path.parent, owned=True)
            _case_conflict(path.parent, path.name)
        if os.path.lexists(path):
            info = _check_path(path, owned=True)
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError(f"Client parent must be an ordinary directory: {path}")
            observed_dirs[relative] = {"device": info.st_dev, "inode": info.st_ino,
                                       "mode": info.st_mode, "owner": getattr(info, "st_uid", 0)}
        else:
            directories.append(relative)
    for name in (RECEIPT, PENDING, EVENTS):
        path = project / name
        _case_conflict(path.parent, path.name)
        if os.path.lexists(path):
            raise FileExistsError(f"Existing adapter state requires inspection: {path}")
    links = _links(runtime["fabric_release"])[1:]
    for link in links:
        path = project / link["path"]
        if path.parent.exists():
            _case_conflict(path.parent, path.name)
        if os.path.lexists(path):
            raise FileExistsError(f"Existing client skill link: {path}")
        _check_path(Path(os.path.abspath(path.parent / link["target"])), owned=True)
    files = []
    release = Path(runtime["fabric_home"]) / "releases" / runtime["fabric_release"] / AGENT_DIRECTORY
    for name in sorted(PERSONAS.values()):
        relative = f".codex/agents/{name}.toml"
        path = project / relative
        if path.parent.exists():
            _case_conflict(path.parent, path.name)
        source = release / path.name
        _check_path(source, owned=True)
        before = observe_file(path) if path.parent.exists() else None
        backup = backup_name(path).relative_to(project).as_posix() if before else None
        temporary = path.with_name(path.name + ".fabric-new")
        if temporary.parent.exists():
            _case_conflict(temporary.parent, temporary.name)
        if os.path.lexists(temporary):
            raise FileExistsError(f"Existing temporary file: {temporary}")
        files.append({"path": relative, "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                      "before": before, "backup": backup})
    from .project_update import _assert_agent_git_visibility
    _assert_agent_git_visibility(project, [item["backup"] for item in files if item["backup"]])
    generated = [RECEIPT, PENDING, EVENTS, *(link["path"] for link in links)]
    # An existing tracked file remains visible to Git.  An ignore rule has no
    # effect on it, and project_git_plan correctly refuses treating it as generated.
    if os.path.lexists(project / ".git"):
        indexed = set(os.fsdecode(value) for value in _git(project, environment, "ls-files", "--cached", "-z").split(b"\0") if value)
    else:
        indexed = set()
    generated.extend(item["path"] for item in files if item["path"] not in indexed)
    plan = {"schema_version": 2, "mode": "codex-project", "client": "codex",
            "journal_protocol": 1,
            "project_root": str(project), "fabric_release": runtime["fabric_release"],
            "release_manifest_sha256": manifest_hash, "format_revision": CODEX_REVISION,
            "directories": sorted(directories), "existing_directories": observed_dirs,
            "links": links, "files": files, "environment": environment.kind,
            "detected_clients": list(detect_client(project).candidates),
            "git": project_git_plan(project, environment, generated),
            "desktop_discovery": "unverified", "claim_restore": "unverified"}
    plan["preview_sha256"] = _digest(plan)
    return plan


def install(target: str | Path, *, expected_preview_sha256: str) -> dict[str, Any]:
    plan = install_preview(target)
    if not isinstance(expected_preview_sha256, str) or not DIGEST_PATTERN.fullmatch(expected_preview_sha256) or plan["preview_sha256"] != expected_preview_sha256:
        raise ValueError("Codex project preview digest is stale or invalid; review a fresh preview")
    project = Path(plan["project_root"])
    receipt = {key: plan[key] for key in ("schema_version", "mode", "client", "project_root", "fabric_release",
               "release_manifest_sha256", "format_revision", "preview_sha256", "directories", "links",
               "desktop_discovery", "claim_restore")}
    receipt["files"] = [{"path": item["path"], "sha256": item["sha256"]} for item in plan["files"]]
    validate_codex_project_installation(receipt)
    _write_new(project, PENDING, _json_bytes(plan))
    return _execute_install(plan, receipt, recovering=False)


def _execute_install(plan: dict[str, Any], receipt: dict[str, Any], *, recovering: bool) -> dict[str, Any]:
    project = Path(plan["project_root"])
    try:
        from .project_update import _assert_agent_git_visibility
        backups = [item["backup"] for item in plan["files"] if item["backup"]]
        _assert_agent_git_visibility(project, backups)
        journal = Journal(project, plan, recovering=recovering)
        for relative in sorted(plan["directories"], key=lambda p: (len(Path(p).parts), p)):
            path = project / relative
            def mkdir(path=path):
                _check_path(path.parent, owned=True)
                path.mkdir(mode=0o700)
            journal.perform("mkdir", relative, mkdir)
        for link in plan["links"]:
            path = project / link["path"]
            def link_action(path=path, link=link):
                _check_path(path.parent, owned=True)
                os.symlink(link["target"].replace("/", os.sep), path, target_is_directory=True)
                _observe_link(project, link)
            journal.perform("link", link["path"], link_action)
        release = project / ".agent-fabric/runtime/releases" / plan["fabric_release"] / AGENT_DIRECTORY
        for item in plan["files"]:
            path = project / item["path"]
            _check_path(path.parent, owned=True)
            if item["before"] is not None:
                def backup_action(path=path, item=item):
                    _assert_agent_git_visibility(project, backups)
                    backup_file(path, item["before"], project / item["backup"])
                journal.perform("backup", item["backup"], backup_action)
            data = (release / path.name).read_bytes()
            if hashlib.sha256(data).hexdigest() != item["sha256"]:
                raise ValueError(f"Release asset changed: {path.name}")
            temporary = path.with_name(path.name + ".fabric-new")
            temporary_relative = temporary.relative_to(project).as_posix()
            journal.perform("stage", temporary_relative, lambda temporary=temporary, data=data: stage_file(temporary, data), consumed_by=item["path"])
            staged = observe_file(temporary)
            def publish_action(path=path, item=item, data=data, staged=staged):
                _assert_agent_git_visibility(project, backups)
                publish_file(path, item["before"], data, staged=staged)
            journal.perform("publish", item["path"], publish_action)
        journal.perform("receipt", RECEIPT, lambda: _write_new(project, RECEIPT, _json_bytes(receipt)))
        if (project / PENDING).read_bytes() != _json_bytes(plan):
            raise ValueError("Pending operation changed during install")
        def verify() -> None:
            _assert_agent_git_visibility(project, backups)
            _check_path(project / RECEIPT, owned=True)
            if (project / RECEIPT).read_bytes() != _json_bytes(receipt):
                raise ValueError("Installed adapter receipt changed")
            for link in plan["links"]:
                _observe_link(project, link)
            for item in plan["files"]:
                observed = observe_file(project / item["path"])
                if observed is None or observed["sha256"] != item["sha256"]:
                    raise ValueError(f"Installed adapter file changed: {item['path']}")
        git_path = plan["git"].get("exclude", RECEIPT)
        if git_path != RECEIPT and Path(git_path) != _git_path(project, detect_environment(), "--git-path info/exclude"):
            raise ValueError("Git exclusion path does not match the project")
        git_plan = dict(plan["git"])
        for key in ("new_contracts", "reserved"):
            git_plan[key] = tuple(git_plan[key])
        if "matches" in git_plan:
            git_plan["matches"] = {path: tuple(match) for path, match in git_plan["matches"].items()}
        journal.perform("git", git_path, lambda: apply_project_git_plan(
            project, detect_environment(), git_plan, verify_ownership=verify))
        journal.finish()
        (project / PENDING).unlink()
        journal.cleanup()
    except (OSError, ValueError) as error:
        raise OSError(f"Codex install incomplete; inspect {PENDING} before recovery: {error}") from error
    return {**plan, "file_installation": "installed", "ownership": RECEIPT,
            "links_observed": len(plan["links"]),
            "backups": [item["backup"] for item in plan["files"] if item["backup"]]}


def uninstall_preview(target: str | Path) -> dict[str, Any]:
    from .codex_project import codex_project_status
    project, runtime, manifest = _runtime(target)
    status = codex_project_status(project)
    if status["file_installation"] != "installed":
        raise ValueError(f"Codex adapter ownership requires inspection: {status}")
    receipt_path = project / RECEIPT
    _check_path(receipt_path, owned=True)
    receipt_data = receipt_path.read_bytes()
    receipt = json.loads(receipt_data)
    validate_codex_project_installation(receipt)
    files = []
    for item in receipt.get("files", []):
        path = project / item["path"]
        current = observe_file(path)
        backup = backup_name(path).relative_to(project).as_posix() if current and current["sha256"] != item["sha256"] else None
        files.append({"path": item["path"], "before": current, "backup": backup})
    from .project_update import _assert_agent_git_visibility
    _assert_agent_git_visibility(project, [item["backup"] for item in files if item["backup"]])
    plan = {"schema_version": 1, "mode": "codex-project-uninstall", "project_root": str(project),
            "journal_protocol": 1,
            "fabric_release": runtime["fabric_release"], "release_manifest_sha256": manifest,
            "receipt_sha256": hashlib.sha256(receipt_data).hexdigest(),
            "directories": receipt["directories"], "links": receipt["links"], "files": files,
            "desktop_discovery": "unverified", "claim_restore": "unverified"}
    plan["preview_sha256"] = _digest(plan)
    return plan


def uninstall(target: str | Path, *, expected_preview_sha256: str) -> dict[str, Any]:
    plan = uninstall_preview(target)
    if not isinstance(expected_preview_sha256, str) or not DIGEST_PATTERN.fullmatch(expected_preview_sha256) or plan["preview_sha256"] != expected_preview_sha256:
        raise ValueError("Codex uninstall preview digest is stale or invalid; review a fresh preview")
    project = Path(plan["project_root"])
    _write_new(project, PENDING, _json_bytes(plan))
    return _execute_uninstall(plan, recovering=False)


def _execute_uninstall(plan: dict[str, Any], *, recovering: bool) -> dict[str, Any]:
    project = Path(plan["project_root"])
    try:
        from .project_update import _assert_agent_git_visibility
        backups = [item["backup"] for item in plan["files"] if item["backup"]]
        _assert_agent_git_visibility(project, backups)
        journal = Journal(project, plan, recovering=recovering)
        for item in plan["files"]:
            path = project / item["path"]
            if item["before"] is None:
                if observe_file(path) is not None:
                    raise ValueError(f"Unexpected agent appeared: {path}")
                continue
            if item["backup"]:
                def backup_action(path=path, item=item):
                    _assert_agent_git_visibility(project, backups)
                    backup_file(path, item["before"], project / item["backup"])
                journal.perform("backup", item["backup"], backup_action)
            def remove_file(path=path, item=item):
                _assert_agent_git_visibility(project, backups)
                if observe_file(path) != item["before"]:
                    raise ValueError(f"Agent changed before removal: {path}")
                path.unlink()
            journal.perform("remove-file", item["path"], remove_file)
        for link in plan["links"]:
            path = project / link["path"]
            def remove_link(path=path, link=link):
                _observe_link(project, link)
                if os.name == "nt" and link["kind"] == "directory":
                    os.rmdir(path)
                else:
                    path.unlink()
            journal.perform("remove-link", link["path"], remove_link)
        receipt = project / RECEIPT
        def remove_receipt():
            _check_path(receipt, owned=True)
            if hashlib.sha256(receipt.read_bytes()).hexdigest() != plan["receipt_sha256"]:
                raise ValueError("Codex ownership changed before removal")
            receipt.unlink()
        journal.perform("remove-receipt", RECEIPT, remove_receipt)
        for relative in sorted(plan["directories"], key=lambda p: (-len(Path(p).parts), p)):
            path = project / relative
            def remove_empty(path=path):
                if path.exists() and not any(path.iterdir()):
                    _check_path(path, owned=True)
                    path.rmdir()
            journal.perform("remove-empty", relative, remove_empty)
        if (project / PENDING).read_bytes() != _json_bytes(plan):
            raise ValueError("Pending uninstall changed")
        journal.finish()
        (project / PENDING).unlink()
        journal.cleanup()
    except (OSError, ValueError) as error:
        raise OSError(f"Codex uninstall incomplete; inspect {PENDING} before recovery: {error}") from error
    return {**plan, "file_installation": "absent",
            "backups": [item["backup"] for item in plan["files"] if item["backup"]]}


def recovery_preview(target: str | Path) -> dict[str, Any]:
    project, runtime, manifest = _runtime(target)
    pending = project / PENDING
    events = project / EVENTS
    pending_exists = os.path.lexists(pending)
    events_exists = os.path.lexists(events)
    if not pending_exists and not events_exists:
        raise ValueError("No pending Codex transaction")
    if events_exists:
        _check_path(events, owned=True)
        event_data = events.read_bytes()
    else:
        event_data = b""
    if pending_exists:
        _check_path(pending, owned=True)
        plan_data = pending.read_bytes()
    else:
        if not event_data:
            raise ValueError("Pending plan and transaction header are missing")
        header = json.loads(event_data.splitlines()[0])
        if not isinstance(header, dict) or header.get("type") != "header" or not isinstance(header.get("plan"), dict):
            raise ValueError("Transaction header is invalid")
        plan_data = _json_bytes(header["plan"])
    plan = json.loads(plan_data)
    if not isinstance(plan, dict) or plan_data != _json_bytes(plan):
        raise ValueError("Pending Codex operation is not canonical")
    unsigned = dict(plan)
    stored = unsigned.pop("preview_sha256", None)
    if plan.get("journal_protocol") != 1 or stored != _digest(unsigned) or plan.get("project_root") != str(project) or plan.get("fabric_release") != runtime["fabric_release"] or plan.get("release_manifest_sha256") != manifest:
        raise ValueError("Pending Codex operation identity or digest changed")
    if plan.get("mode") not in {"codex-project", "codex-project-uninstall"}:
        raise ValueError("Unknown Codex operation")
    allowed_dirs = {".codex", ".codex/agents", ".agents", ".agents/skills"}
    if not isinstance(plan.get("directories"), list) or not set(plan["directories"]).issubset(allowed_dirs):
        raise ValueError("Pending Codex directory inventory is invalid")
    expected_links = _links(runtime["fabric_release"])
    if plan.get("links") not in (expected_links, expected_links[1:]):
        raise ValueError("Pending Codex links are invalid")
    allowed_files = {f".codex/agents/{name}.toml" for name in PERSONAS.values()}
    files = plan.get("files")
    if not isinstance(files, list) or any(not isinstance(item, dict) or item.get("path") not in allowed_files for item in files):
        raise ValueError("Pending Codex file inventory is invalid")
    if len({item["path"] for item in files}) != len(files):
        raise ValueError("Duplicate pending Codex file")
    if plan["mode"] == "codex-project":
        if plan["links"] != expected_links[1:] or {item["path"] for item in files} != allowed_files:
            raise ValueError("Pending installation inventory is incomplete")
        allowed_git = {RECEIPT, PENDING, EVENTS, *(link["path"] for link in expected_links[1:]), *allowed_files}
        git = plan.get("git")
        if not isinstance(git, dict) or not isinstance(git.get("paths"), list) or not set(git["paths"]).issubset(allowed_git):
            raise ValueError("Pending Git inventory escapes Codex adapter scope")
    elif ((plan["links"] == expected_links and files) or
          (plan["links"] == expected_links[1:] and {item["path"] for item in files} not in (allowed_files, allowed_files - {".codex/agents/daedalus.toml"}))):
        raise ValueError("Pending uninstall inventory does not match the adapter version")
    for item in files:
        backup = item.get("backup")
        if backup is not None and not re.fullmatch(re.escape(item["path"]) + r"\.user-backup\.[1-9][0-9]*", backup):
            raise ValueError("Pending Codex backup path is invalid")
    from .project_update import _assert_agent_git_visibility
    _assert_agent_git_visibility(project, [item["backup"] for item in files if item["backup"]])
    if event_data:
        Journal(project, plan, recovering=True)
    result = {"mode": "codex-project-recovery", "project_root": str(project),
              "operation": plan["mode"], "pending_sha256": hashlib.sha256(plan_data).hexdigest(),
              "events_sha256": hashlib.sha256(event_data).hexdigest(),
              "pending_present": pending_exists, "events_present": events_exists}
    result["preview_sha256"] = _digest(result)
    return result


def recover(target: str | Path, *, expected_preview_sha256: str) -> dict[str, Any]:
    preview = recovery_preview(target)
    if not isinstance(expected_preview_sha256, str) or not DIGEST_PATTERN.fullmatch(expected_preview_sha256) or preview["preview_sha256"] != expected_preview_sha256:
        raise ValueError("Codex recovery preview digest is stale or invalid")
    project = Path(preview["project_root"])
    if preview["pending_present"]:
        plan = json.loads((project / PENDING).read_bytes())
    else:
        plan = json.loads((project / EVENTS).read_bytes().splitlines()[0])["plan"]
        _write_new(project, PENDING, _json_bytes(plan))
    if not preview["events_present"]:
        journal = Journal(project, plan, recovering=False)
        journal.finish()
    if plan["mode"] == "codex-project-uninstall":
        return _execute_uninstall(plan, recovering=True)
    receipt = {key: plan[key] for key in ("schema_version", "mode", "client", "project_root", "fabric_release",
               "release_manifest_sha256", "format_revision", "preview_sha256", "directories", "links",
               "desktop_discovery", "claim_restore")}
    receipt["files"] = [{"path": item["path"], "sha256": item["sha256"]} for item in plan["files"]]
    validate_codex_project_installation(receipt)
    return _execute_install(plan, receipt, recovering=True)
