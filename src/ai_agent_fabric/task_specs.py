from __future__ import annotations

import json
import hashlib
import os
import re
import shutil
import subprocess
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path, PureWindowsPath

from .project_state import state_path
from .identifiers import require_task_id, slugify


WORK_CLASSES = {"small-bug", "planned"}
WORKFLOW_STEPS = {
    "small-bug": ("intake", "evidence", "implementation", "review", "validation", "close-out", "rollout"),
    "planned": ("intake", "discovery", "plan", "kepler", "human-approval", "implementation", "review", "validation", "close-out", "rollout"),
}
OUT_OF_SCOPE_DISPOSITIONS = {"none", "backlog", "amendment-request"}
TASK_METADATA_FIELDS = {"schema_version", "id", "title", "work_class", "status", "tracker", "workflow"}


def task_root(project_root: Path) -> Path:
    root = project_root.resolve()
    profile_path = state_path(root, "profile.json")
    relative_root = "docs/specs"
    if profile_path.is_file():
        try:
            profile = json.loads(profile_path.read_text(encoding="utf-8"))
            configured_root = profile.get("task_specs", {}).get("root", relative_root)
        except (json.JSONDecodeError, AttributeError):
            raise ValueError(f"Invalid project profile: {profile_path}") from None
        if not isinstance(configured_root, str) or not configured_root.strip():
            raise ValueError("profile.task_specs.root must be a non-empty relative path")
        relative_root = configured_root
    candidate = Path(relative_root)
    windows_candidate = PureWindowsPath(relative_root)
    if (
        candidate.is_absolute()
        or windows_candidate.is_absolute()
        or bool(windows_candidate.root)
        or ".." in candidate.parts
        or ".." in windows_candidate.parts
    ):
        raise ValueError("profile.task_specs.root must stay within the project root")
    resolved = (root / candidate).resolve()
    if root != resolved and root not in resolved.parents:
        raise ValueError("profile.task_specs.root must stay within the project root")
    return resolved


def package_path(project_root: Path, task_id: str) -> Path:
    safe_id = require_task_id(task_id)
    return _contained_package_path(task_root(project_root), "active", safe_id)


def archived_package_path(project_root: Path, task_id: str) -> Path:
    return _contained_package_path(task_root(project_root), "archived", require_task_id(task_id))


def _contained_package_path(root: Path, state: str, task_id: str) -> Path:
    candidate = root / state / task_id
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError(f"Task package path escapes the configured task root: {state}/{task_id}")
    return resolved


def _package_file(package: Path, relative: str) -> Path:
    candidate = package / relative
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as error:
        raise ValueError(f"Task artifact is missing or cannot be resolved: {relative}") from error
    if not resolved.is_relative_to(package) or not resolved.is_file():
        raise ValueError(f"Task artifact escapes its package or is not a file: {relative}")
    return resolved


def _write(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")


def _write_json_atomic(path: Path, value: dict[str, object]) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def _artifact_digests(package: Path, research_baseline_sha256: str | None = None) -> dict[str, str]:
    """Hash immutable planning inputs, accepting only line-appended runtime research.

    A reviewed `research.md` remains part of the approval boundary.  Once it has
    been reviewed, later execution observations may be appended on complete-line
    boundaries, but cannot alter the reviewed prefix.
    """
    digests = {
        artifact: hashlib.sha256(_package_file(package, artifact).read_bytes()).hexdigest()
        for artifact in ("spec.md", "plan.md")
    }
    research_bytes = _package_file(package, "research.md").read_bytes()
    full_digest = hashlib.sha256(research_bytes).hexdigest()
    if research_baseline_sha256 is not None and full_digest != research_baseline_sha256:
        for boundary in _line_boundaries(research_bytes):
            if hashlib.sha256(research_bytes[:boundary]).hexdigest() == research_baseline_sha256:
                full_digest = research_baseline_sha256
                break
    return {"spec.md": digests["spec.md"], "research.md": full_digest, "plan.md": digests["plan.md"]}


def _line_boundaries(content: bytes) -> list[int]:
    """Return every safe append boundary, including the unchanged full artifact."""
    boundaries = [index + 1 for index, byte in enumerate(content) if byte == ord("\n")]
    if len(content) not in boundaries:
        boundaries.append(len(content))
    return boundaries


def _research_baseline_sha256(verdict: dict[str, object]) -> str | None:
    digests = verdict.get("artifact_digests")
    value = digests.get("research.md") if isinstance(digests, dict) else None
    return value if isinstance(value, str) and len(value) == 64 else None


def _task_metadata(task_id: str, title: str, work_class: str) -> str:
    return json.dumps(
        {
            "schema_version": 1,
            "id": task_id,
            "title": title,
            "work_class": work_class,
            "status": "active",
            "tracker": {"provider": "none", "reference": None, "url": None},
            "workflow": {"schema_version": 1, "spec_revision": 1, "plan_revision": 1},
        },
        ensure_ascii=False,
        indent=2,
    ) + "\n"


def preview_missing_task_metadata(
    project_root: Path,
    task_id: str,
    *,
    memory_evidence: dict[str, object] | None = None,
    owner_values: dict[str, object] | None = None,
) -> dict[str, object]:
    """Build a read-only, provenance-bound proposal for one absent task.json."""
    root = project_root.resolve()
    stable_id = require_task_id(task_id)
    active_package = package_path(root, stable_id)
    archived_package = archived_package_path(root, stable_id)
    packages = [
        ("active", active_package),
        ("archived", archived_package),
    ]
    packages = [(state, package) for state, package in packages if package.is_dir()]
    if not packages:
        raise FileNotFoundError(f"Task package does not exist: {active_package}")
    for _, package in packages:
        metadata_path = package / "task.json"
        try:
            metadata_path.lstat()
        except FileNotFoundError:
            pass
        else:
            raise FileExistsError(f"task.json already exists and will not be replaced: {metadata_path}")

    owner = {} if owner_values is None else owner_values
    owner_fields = {"title", "work_class", "tracker", "workflow"}
    if not isinstance(owner, dict) or set(owner) - owner_fields:
        raise ValueError("Owner-supplied recovery values may include only title, work_class, tracker, and workflow")

    candidates: dict[str, list[dict[str, object]]] = {field: [] for field in TASK_METADATA_FIELDS}
    sources: list[dict[str, object]] = []
    conflicts: list[dict[str, object]] = []
    incomplete_sources: list[dict[str, object]] = []

    def add_candidate(field: str, value: object, source: dict[str, object]) -> None:
        candidates[field].append({"value": value, "source": source})

    def note_file_source(package: Path, relative: str, kind: str) -> tuple[bytes, dict[str, object]] | None:
        path = package / relative
        source_base = {
            "kind": kind,
            "path": f"{package.relative_to(root).as_posix()}/{relative}",
        }
        try:
            path.lstat()
        except FileNotFoundError:
            sources.append({**source_base, "status": "missing"})
            return None
        except OSError as error:
            item = {**source_base, "status": "unreadable", "reason": error.strerror or str(error)}
            sources.append(item)
            incomplete_sources.append(item)
            return None
        try:
            resolved = _package_file(package, relative)
        except (OSError, ValueError) as error:
            item = {**source_base, "status": "unsafe-or-unreadable", "reason": str(error)}
            sources.append(item)
            incomplete_sources.append(item)
            return None
        try:
            raw = resolved.read_bytes()
        except OSError as error:
            item = {**source_base, "status": "unreadable", "reason": error.strerror or str(error)}
            sources.append(item)
            incomplete_sources.append(item)
            return None
        source = {
            **source_base,
            "status": "readable",
            "sha256": hashlib.sha256(raw).hexdigest(),
        }
        sources.append(source)
        return raw, source

    add_candidate("schema_version", 1, {"kind": "task-metadata-schema", "value": 1})
    add_candidate("id", stable_id, {"kind": "package-directory", "path": f"{task_root(root).relative_to(root).as_posix()}/active/{stable_id}"})
    package_states = [state for state, _ in packages]
    for state, package in packages:
        add_candidate("status", state, {"kind": "package-location", "path": package.relative_to(root).as_posix()})
    for state, package in packages:
        for relative in ("tasks.md", "spec.md"):
            item = note_file_source(package, relative, "task-document")
            if item is None:
                continue
            raw, source = item
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                item = {**source, "status": "invalid-utf8", "inspection_complete": False}
                sources.append(item)
                incomplete_sources.append(item)
                continue
            if relative == "tasks.md":
                heading = re.search(r"(?m)^#\s+Tasks\s+—\s+(.+?)\s*$", text)
            else:
                heading = re.search(r"(?m)^#\s+(.+?)\s*$", text)
            if heading and heading.group(1).strip():
                add_candidate("title", heading.group(1).strip(), source)

        planned_artifacts = []
        for relative in ("spec.md", "research.md", "plan.md", "kepler.md", "kepler.json", "approval.json"):
            item = note_file_source(package, relative, "task-artifact")
            if item is not None:
                planned_artifacts.append(item[1])
        if planned_artifacts:
            for source in planned_artifacts:
                add_candidate("work_class", "planned", source)

        for relative in ("kepler.json", "approval.json"):
            item = note_file_source(package, relative, "workflow-artifact")
            if item is None:
                continue
            raw, source = item
            try:
                value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_mvp_fields)
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                item = {**source, "status": "invalid-json", "inspection_complete": False}
                sources.append(item)
                incomplete_sources.append(item)
                continue
            if not isinstance(value, dict):
                item = {**source, "status": "invalid-object", "inspection_complete": False}
                sources.append(item)
                incomplete_sources.append(item)
                continue
            spec_revision = value.get("spec_revision")
            plan_revision = value.get("plan_revision")
            if type(spec_revision) is int and spec_revision >= 1 and type(plan_revision) is int and plan_revision >= 1:
                add_candidate("workflow", {
                    "schema_version": 1,
                    "spec_revision": spec_revision,
                    "plan_revision": plan_revision,
                }, source)
            else:
                item = {**source, "status": "missing-or-invalid-revisions", "inspection_complete": False}
                sources.append(item)
                incomplete_sources.append(item)

    if memory_evidence is not None:
        memory_bytes = _canonical_json_bytes(memory_evidence)
        memory_source = {"kind": "project-task-memory", "sha256": hashlib.sha256(memory_bytes).hexdigest()}
        if memory_evidence.get("status") == "unavailable":
            item = {**memory_source, "status": "unavailable", "inspection_complete": False}
            sources.append(item)
            incomplete_sources.append(item)
        elif memory_evidence.get("status") == "missing":
            sources.append({**memory_source, "status": "missing", "inspection_complete": True})
        elif memory_evidence.get("status") == "task-session-not-found":
            sources.append({**memory_source, "status": "task-session-not-found", "inspection_complete": True})
        else:
            sources.append({**memory_source, "status": "inspected", "inspection_complete": True})
        title = memory_evidence.get("title")
        if isinstance(title, str) and title.strip():
            add_candidate("title", title.strip(), memory_source)
        step_ids = memory_evidence.get("step_ids")
        if isinstance(step_ids, list) and all(isinstance(item, str) for item in step_ids):
            observed = set(step_ids)
            for work_class, steps in WORKFLOW_STEPS.items():
                if observed == set(steps):
                    add_candidate("work_class", work_class, memory_source)

    git_sources, git_conflicts = _git_task_metadata_evidence(root, packages, stable_id)
    sources.extend(git_sources)
    conflicts.extend(git_conflicts)
    incomplete_sources.extend(source for source in git_sources if source.get("inspection_complete") is False)
    for source in git_sources:
        metadata = source.get("metadata")
        if not isinstance(metadata, dict):
            continue
        for field in TASK_METADATA_FIELDS:
            if field in metadata:
                add_candidate(field, metadata[field], source)

    for field, value in owner.items():
        if not _valid_metadata_field(field, value, stable_id):
            raise ValueError(f"Invalid owner-supplied task metadata field: {field}")
        add_candidate(field, value, {"kind": "owner-supplied"})

    proposed: dict[str, object] = {}
    unknown: list[str] = []
    for field in ("schema_version", "id", "title", "work_class", "status", "tracker", "workflow"):
        field_candidates = candidates[field]
        distinct: dict[bytes, dict[str, object]] = {}
        for candidate in field_candidates:
            key = _canonical_json_bytes(candidate["value"])
            distinct.setdefault(key, candidate)
        if len(distinct) > 1:
            conflicts.append({"field": field, "values": list(field_candidates)})
            proposed[field] = None
        elif not distinct:
            unknown.append(field)
            proposed[field] = None
        else:
            proposed[field] = next(iter(distinct.values()))["value"]

    conflict_fields = {item.get("field") for item in conflicts}
    inspection_complete = not incomplete_sources
    ready = inspection_complete and not unknown and not conflicts and all(
        _valid_metadata_field(field, value, stable_id) for field, value in proposed.items()
    )
    preview: dict[str, object] = {
        "task_id": stable_id,
        "package_states": package_states,
        "metadata_state": "missing",
        "proposed_metadata": proposed,
        "field_evidence": candidates,
        "unknown_fields": unknown,
        "conflicts": conflicts,
        "conflict_fields": sorted(field for field in conflict_fields if isinstance(field, str)),
        "sources": sources,
        "incomplete_sources": incomplete_sources,
        "inspection_complete": inspection_complete,
        "owner_values": owner,
        "ready": ready,
    }
    preview["preview_sha256"] = hashlib.sha256(_canonical_json_bytes(preview)).hexdigest()
    return preview


def apply_missing_task_metadata(
    project_root: Path,
    task_id: str,
    reviewed_preview_sha256: str,
    *,
    memory_evidence: dict[str, object] | None = None,
    owner_values: dict[str, object] | None = None,
) -> dict[str, object]:
    """Create only the absent task.json after rechecking the exact preview."""
    if not isinstance(reviewed_preview_sha256, str) or not re.fullmatch(r"[a-f0-9]{64}", reviewed_preview_sha256):
        raise ValueError("A lowercase SHA-256 of the reviewed metadata preview is required")
    preview = preview_missing_task_metadata(
        project_root, task_id, memory_evidence=memory_evidence, owner_values=owner_values,
    )
    if preview["preview_sha256"] != reviewed_preview_sha256:
        raise ValueError("Task evidence changed after metadata recovery preview; inspect a fresh preview")
    if not preview["ready"]:
        reasons = []
        if not preview["inspection_complete"]:
            reasons.append("incomplete evidence inspection")
        if preview["unknown_fields"]:
            reasons.append("unknown fields: " + ", ".join(str(item) for item in preview["unknown_fields"]))
        if preview["conflicts"]:
            reasons.append("conflicting evidence: " + ", ".join(str(item.get("field")) for item in preview["conflicts"]))
        raise ValueError("Cannot recover task metadata with unresolved evidence (" + "; ".join(reasons) + ")")
    root = project_root.resolve()
    stable_id = str(preview["task_id"])
    state = preview["package_states"][0]
    package = package_path(root, stable_id) if state == "active" else archived_package_path(root, stable_id)
    path = package / "task.json"
    metadata = preview["proposed_metadata"]
    if not isinstance(metadata, dict):
        raise ValueError("Recovery preview did not contain task metadata")
    content = json.dumps(metadata, ensure_ascii=False, indent=2) + "\n"
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    except FileExistsError:
        raise FileExistsError(f"task.json appeared after preview and was not replaced: {path}") from None
    identity = os.fstat(descriptor)
    failure: OSError | None = None
    try:
        remaining = memoryview(content.encode("utf-8"))
        while remaining:
            written = os.write(descriptor, remaining)
            if written <= 0:
                raise OSError("write made no progress")
            remaining = remaining[written:]
        os.fsync(descriptor)
    except OSError as error:
        failure = error
    try:
        os.close(descriptor)
    except OSError as error:
        if failure is None:
            failure = error
    if failure is not None:
        cleanup_error: OSError | None = None
        try:
            current = path.lstat()
            if current.st_dev == identity.st_dev and current.st_ino == identity.st_ino:
                path.unlink()
        except FileNotFoundError:
            pass
        except OSError as error:
            cleanup_error = error
        if cleanup_error is not None:
            raise ValueError(
                f"Metadata write failed and its partial file could not be removed: {path}"
            ) from failure
        raise ValueError("Unable to create missing task.json; partial output was removed") from failure
    raw = content.encode("utf-8")
    return {
        "task_id": stable_id,
        "path": path.relative_to(root).as_posix(),
        "created": True,
        "metadata_sha256": hashlib.sha256(raw).hexdigest(),
        "preview_sha256": reviewed_preview_sha256,
    }


def _valid_metadata_field(field: str, value: object, task_id: str) -> bool:
    if field == "schema_version":
        return type(value) is int and value == 1
    if field == "id":
        return isinstance(value, str) and value == task_id
    if field == "title":
        return isinstance(value, str) and bool(value.strip())
    if field == "work_class":
        return isinstance(value, str) and value in WORK_CLASSES
    if field == "status":
        return isinstance(value, str) and value in {"active", "archived"}
    if field == "tracker":
        return (
            isinstance(value, dict)
            and set(value) == {"provider", "reference", "url"}
            and isinstance(value.get("provider"), str)
            and bool(value["provider"].strip())
            and all(value.get(key) is None or isinstance(value[key], str) for key in ("reference", "url"))
        )
    if field == "workflow":
        return (
            isinstance(value, dict)
            and set(value) == {"schema_version", "spec_revision", "plan_revision"}
            and type(value.get("schema_version")) is int
            and value["schema_version"] == 1
            and all(type(value.get(key)) is int and value[key] >= 1 for key in ("spec_revision", "plan_revision"))
        )
    return False


def _canonical_json_bytes(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _git_task_metadata_evidence(
    root: Path,
    packages: list[tuple[str, Path]],
    task_id: str,
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    sources: list[dict[str, object]] = []
    conflicts: list[dict[str, object]] = []
    try:
        repository_result = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5, check=False,
        )
    except FileNotFoundError as error:
        return [{"kind": "git-repository", "status": "unavailable", "inspection_complete": False,
                 "reason": error.strerror or str(error)}], conflicts
    except (OSError, subprocess.TimeoutExpired) as error:
        status = "timeout" if isinstance(error, subprocess.TimeoutExpired) else "error"
        return [{"kind": "git-repository", "status": status, "inspection_complete": False,
                 "reason": str(error)}], conflicts
    if repository_result.returncode != 0:
        if not _has_git_marker(root):
            return [{"kind": "git-history", "status": "not-a-repository", "inspection_complete": True}], conflicts
        return [{"kind": "git-repository", "status": "error", "inspection_complete": False,
                 "reason": repository_result.stderr.strip() or "Git repository inspection failed"}], conflicts
    try:
        refs_result = subprocess.run(
            ["git", "-C", str(root), "for-each-ref", "--format=%(refname)",
             "refs/heads", "refs/remotes", "refs/tags"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        status = "timeout" if isinstance(error, subprocess.TimeoutExpired) else "error"
        return [{"kind": "git-ref-inventory", "status": status, "inspection_complete": False,
                 "reason": str(error)}], conflicts
    if refs_result.returncode != 0:
        return [{"kind": "git-ref-inventory", "status": "error", "inspection_complete": False,
                 "reason": refs_result.stderr.strip() or "Git ref inventory failed"}], conflicts
    sources.append({"kind": "git-ref-inventory", "status": "complete", "inspection_complete": True,
                    "refs": refs_result.stdout.splitlines()})
    refs = ["HEAD", *refs_result.stdout.splitlines()]
    seen: set[tuple[str, str]] = set()
    for _, package in packages:
        for reference in refs:
            relative = (package / "task.json").relative_to(root).as_posix()
            try:
                log = subprocess.run(
                    ["git", "-C", str(root), "log", "-1", "--diff-filter=ACMRT", "--format=%H", reference, "--", relative],
                    capture_output=True, text=True, encoding="ascii", errors="replace", timeout=5, check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as error:
                status = "timeout" if isinstance(error, subprocess.TimeoutExpired) else "error"
                sources.append({"kind": "git-history", "reference": reference, "path": relative,
                                "status": status, "inspection_complete": False, "reason": str(error)})
                continue
            if log.returncode != 0:
                sources.append({"kind": "git-history", "reference": reference, "path": relative,
                                "status": "error", "inspection_complete": False,
                                "reason": log.stderr.strip() or "Git history lookup failed"})
                continue
            if not log.stdout.strip():
                sources.append({"kind": "git-history", "reference": reference, "path": relative,
                                "status": "no-task-metadata", "inspection_complete": True})
                continue
            commit = log.stdout.strip().splitlines()[0]
            key = (commit, relative)
            if key in seen:
                continue
            seen.add(key)
            try:
                shown = subprocess.run(
                    ["git", "-C", str(root), "show", f"{commit}:{relative}"],
                    capture_output=True, timeout=5, check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as error:
                status = "timeout" if isinstance(error, subprocess.TimeoutExpired) else "error"
                sources.append({"kind": "git-task-metadata", "reference": reference, "commit": commit,
                                "path": relative, "status": status, "inspection_complete": False,
                                "reason": str(error)})
                continue
            if shown.returncode != 0:
                sources.append({"kind": "git-task-metadata", "reference": reference, "commit": commit,
                                "path": relative, "status": "error", "inspection_complete": False,
                                "reason": shown.stderr.decode("utf-8", errors="replace").strip() or "Git object read failed"})
                continue
            raw = shown.stdout
            source: dict[str, object] = {
                "kind": "git-task-metadata",
                "reference": reference,
                "commit": commit,
                "path": relative,
                "sha256": hashlib.sha256(raw).hexdigest(),
            }
            try:
                metadata = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_mvp_fields)
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                sources.append({**source, "status": "invalid-json", "inspection_complete": False})
                continue
            if not isinstance(metadata, dict):
                sources.append({**source, "status": "invalid-object", "inspection_complete": False})
                continue
            if metadata.get("id") != task_id:
                conflicts.append({
                    "field": "id",
                    "values": [
                        {"value": task_id, "source": {"kind": "package-directory", "path": relative.rsplit("/", 1)[0]}},
                        {"value": metadata.get("id"), "source": source},
                    ],
                })
                sources.append({**source, "status": "task-id-mismatch", "inspection_complete": True})
                continue
            if set(metadata) != TASK_METADATA_FIELDS or not all(
                _valid_metadata_field(field, metadata.get(field), task_id) for field in TASK_METADATA_FIELDS
            ):
                sources.append({**source, "status": "invalid-metadata", "inspection_complete": False})
                continue
            sources.append({**source, "status": "valid", "inspection_complete": True, "metadata": metadata})
    return sources, conflicts


def _has_git_marker(root: Path) -> bool:
    current = root
    while True:
        try:
            (current / ".git").lstat()
            return True
        except FileNotFoundError:
            pass
        except OSError:
            return True
        if current.parent == current:
            return False
        current = current.parent


def create_task(project_root: Path, title: str, work_class: str, task_id: str | None = None, *, new_product: bool = False) -> Path:
    """Создать обычный пакет; opt-in от start меняет только начальные артефакты discovery."""
    root = project_root.resolve()
    if not root.is_dir():
        raise ValueError(f"Target repository does not exist: {root}")
    if work_class not in WORK_CLASSES:
        raise ValueError(f"Unsupported work class: {work_class}")
    if new_product and work_class != "planned":
        raise ValueError("New Product requires planned work")
    if new_product:
        require_new_product_client(root)
    stable_id = require_task_id(task_id) if task_id is not None else slugify(title)
    package = package_path(root, stable_id)
    if package.exists():
        raise FileExistsError(f"Task package already exists: {package}")
    evidence = package / "evidence"
    evidence.mkdir(parents=True)
    _write(package / "task.json", _task_metadata(stable_id, title, work_class))
    checklist = "\n".join(f"- [ ] `{step}`" for step in WORKFLOW_STEPS[work_class])
    _write(package / "tasks.md", f"# Tasks — {title}\n\n{checklist}\n")
    _write(evidence / "README.md", "# Evidence\n\nStore durable verification evidence here.\n")
    if work_class == "planned":
        _write(package / "spec.md", f"# {title}\n\n## User Value\n\n## Scope\n\n## Non-Goals\n\n## Acceptance Criteria\n\n## Constraints\n\n## Open Questions\n")
        _write(package / "research.md", f"# Research — {title}\n\n## Evidence\n\n## Options\n\n## Rejected approaches\n\n## Runtime observations\n\nAppend execution evidence below this heading; do not edit the reviewed planning sections.\n")
        _write(package / "plan.md", f"# Plan — {title}\n\n## Analysis\n\n## Architecture\n\n## Implementation\n\n## Validation\n")
        artifact_digests = _artifact_digests(package)
        _write(package / "kepler.md", "# KEPLER verdict\n\nStatus: pending\n\n## Evidence reviewed\n\n## Scope boundary\n\n## Verdict\n")
        _write(
            package / "kepler.json",
            json.dumps(
                {
                    "schema_version": 1,
                    "spec_revision": 1,
                    "plan_revision": 1,
                    "verdict": "pending",
                    "reviewed_artifacts": ["spec.md", "research.md", "plan.md"],
                    "artifact_digests": artifact_digests,
                    "out_of_scope_disposition": "none",
                },
                ensure_ascii=False,
                indent=2,
            ) + "\n",
        )
        _write(
            package / "approval.json",
            json.dumps(
                {
                    "schema_version": 1,
                    "spec_revision": 1,
                    "plan_revision": 1,
                    "artifact_digests": artifact_digests,
                    "kepler_verdict_sha256": None,
                    "approved": False,
                    "approved_by": None,
                    "approval_method": None,
                    "approved_at": None,
                },
                ensure_ascii=False,
                indent=2,
            ) + "\n",
        )
        session_state = "# Session state\n\nStatus: PENDING\n\n## Progress\n\n- [ ] Task not started\n"
        if new_product:
            _write_json_atomic(package / "mvp-scope.json", {
                "schema_version": 1,
                "scope": [],
                "exclusions": [],
                "acceptance_criteria": [],
                "constraints": [],
            })
            session_state = (
                "# Session state\n\nMode: new-product\n\nStatus: PENDING\n\n"
                "## Progress\n\n- [ ] Socrates chat not claimed; discovery not started\n\n"
                "## Next open question\n\nWho is the first user, and what problem should this product solve for them?\n\n"
                "## Discovery decisions\n\nRecord agreed facts, alternatives, assumptions, and deferred ideas here.\n\n"
                "## MVP owner decision\n\nPending. Before normal planning, present the exact MVP scope, non-goals, "
                "acceptance criteria, and constraints from mvp-scope.json; spec.md explains the proposal and risks. "
                "Use socrates approve-mvp --preview, then record the owner's explicit decision with "
                "--reviewed-scope-sha256, chat reference, and task-local evidence artifact. "
                "Reuse an existing explicit chat decision if it covers this exact contract; do not ask twice. "
                "Editorial spec edits do not revoke MVP approval. Summarize it here; "
                "this note alone does not unlock planning.\n"
            )
        _write(package / "session-state.md", session_state)
    return package


def new_product_context(project_root: Path, task_id: str) -> dict[str, str]:
    """Для start/restore прочитать opt-in и вопрос из пакета, не создавая новую память."""
    package = package_path(project_root, task_id)
    state = package / "session-state.md"
    if not state.exists() and not state.is_symlink():
        return {}
    content = _package_file(package, "session-state.md").read_text(encoding="utf-8")
    if "Mode: new-product" not in content.splitlines():
        return {}
    heading = "## Next open question\n"
    if content.count(heading) != 1:
        raise ValueError("New Product session-state.md requires one Next open question heading")
    question = content.split(heading, 1)[1].split("\n## ", 1)[0].strip()
    return {
        "mode": "new-product",
        "skill": "agent-fabric-new-product",
        "session_state": str(state.relative_to(project_root.resolve())).replace("\\", "/"),
        "next_open_question": question,
    }


def require_new_product_client(project_root: Path) -> None:
    """Ограничить opt-in из CLI и create_task привязкой Codex; установку plugin не выполнять."""
    binding = _load_json_object(state_path(project_root, "fabric-binding.json"), "project binding")
    if binding.get("client") != "codex":
        raise ValueError("New Product v1 requires a Codex-bound project")


def new_product_mvp_preview(project_root: Path, task_id: str) -> dict[str, object]:
    """Preview the MVP contract without granting approval; spec metadata is informational."""
    if not new_product_context(project_root, task_id):
        raise ValueError("MVP approval requires the saved New Product mode and session state")
    require_new_product_client(project_root)
    errors = validate_task(project_root, task_id)
    if errors:
        raise ValueError("Cannot approve invalid New Product package: " + "; ".join(errors))
    package = package_path(project_root, task_id)
    metadata = _load_json_object(_package_file(package, "task.json"), "task metadata")
    if metadata["id"] != task_id or metadata["work_class"] != "planned":
        raise ValueError("MVP approval requires the matching planned New Product task")
    try:
        scope_path = _package_file(package, "mvp-scope.json")
    except ValueError:
        raise ValueError(
            "New Product requires authoritative mvp-scope.json. Populate it from the agreed MVP contract, "
            "preview and attest it; legacy spec-only approvals cannot authorize it. Reuse the exact prior "
            "explicit owner decision only if its scope matches; do not ask a duplicate question."
        ) from None
    try:
        scope = json.loads(scope_path.read_text(encoding="utf-8"), object_pairs_hook=_unique_mvp_fields)
    except (OSError, ValueError):
        raise ValueError("mvp-scope.json must be valid JSON without duplicate keys") from None
    fields = {"scope", "exclusions", "acceptance_criteria", "constraints"}
    if (
        not isinstance(scope, dict)
        or set(scope) != fields | {"schema_version"}
        or type(scope.get("schema_version")) is not int
        or scope["schema_version"] != 1
        or any(
            not isinstance(scope[field], list)
            or any(not isinstance(item, str) or not item.strip() for item in scope[field])
            for field in fields
        )
        or not scope["scope"]
        or not scope["acceptance_criteria"]
    ):
        raise ValueError(
            "mvp-scope.json requires exactly schema_version 1 and string arrays scope, exclusions, "
            "acceptance_criteria, constraints; scope and acceptance_criteria must not be empty"
        )
    canonical = json.dumps(scope, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return {
        "task_id": task_id,
        "scope": scope,
        "scope_sha256": hashlib.sha256(canonical).hexdigest(),
        "scope_artifact": str((package / "mvp-scope.json").relative_to(project_root.resolve())).replace("\\", "/"),
        "spec_revision": metadata["workflow"]["spec_revision"],
        "spec_sha256": _sha256_file(_package_file(package, "spec.md")),
    }


def _unique_mvp_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value: dict[str, object] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Duplicate MVP contract key")
        value[key] = item
    return value


def workflow_steps(work_class: str) -> list[str]:
    if work_class not in WORKFLOW_STEPS:
        raise ValueError(f"Unsupported work class: {work_class}")
    return list(WORKFLOW_STEPS[work_class])


def archive_task(project_root: Path, task_id: str, reason: str) -> Path:
    """Move a validated task package to a recoverable archive without deletion."""
    package = package_path(project_root, task_id)
    errors = validate_task(project_root, task_id)
    if errors:
        raise ValueError("Cannot archive invalid task package: " + "; ".join(errors))
    if not reason.strip():
        raise ValueError("An archive reason is required")
    destination = archived_package_path(project_root, task_id)
    if destination.exists():
        raise FileExistsError(f"Archived task already exists: {destination}")
    metadata_path = _package_file(package, "task.json")
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    metadata["status"] = "archived"
    _write(metadata_path, json.dumps(metadata, ensure_ascii=False, indent=2) + "\n")
    _write(package / "archive.json", json.dumps({"schema_version": 1, "reason": reason.strip()}, ensure_ascii=False, indent=2) + "\n")
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(package), str(destination))
    return destination


def validate_task(project_root: Path, task_id: str) -> list[str]:
    try:
        package = package_path(project_root, task_id)
    except ValueError as error:
        return [str(error)]
    if not package.is_dir():
        return [f"Task package does not exist: {package}"]
    errors: list[str] = []
    try:
        metadata_path = _package_file(package, "task.json")
    except ValueError:
        return ["Missing task.json"]
    try:
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return ["task.json is not valid JSON"]
    if not isinstance(metadata, dict):
        return ["task.json must be a JSON object"]
    if set(metadata) != TASK_METADATA_FIELDS:
        return ["task.json must use the declared metadata shape"]
    if type(metadata.get("schema_version")) is not int or metadata["schema_version"] != 1 or not isinstance(metadata.get("id"), str) or not isinstance(metadata.get("title"), str) or not metadata["title"].strip():
        return ["task.json must declare schema_version 1 plus non-empty id and title"]
    try:
        require_task_id(metadata["id"])
    except ValueError:
        return ["task.json.id must be lowercase ASCII kebab-case"]
    if metadata["id"] != task_id:
        return ["task.json.id must match its task package"]
    if metadata.get("status") not in {"active", "archived"}:
        return ["task.json has an unsupported status"]
    tracker = metadata.get("tracker")
    if (
        not isinstance(tracker, dict)
        or set(tracker) != {"provider", "reference", "url"}
        or not isinstance(tracker.get("provider"), str)
        or not tracker["provider"].strip()
        or any(tracker.get(field) is not None and not isinstance(tracker[field], str) for field in ("reference", "url"))
    ):
        return ["task.json must declare a valid tracker reference"]
    workflow = metadata.get("workflow")
    if (
        not isinstance(workflow, dict)
        or set(workflow) != {"schema_version", "spec_revision", "plan_revision"}
        or type(workflow.get("schema_version")) is not int
        or workflow["schema_version"] != 1
        or not all(type(workflow.get(field)) is int and workflow[field] >= 1 for field in ("spec_revision", "plan_revision"))
    ):
        return ["task.json must declare valid workflow revisions"]
    work_class = metadata.get("work_class")
    if work_class not in WORK_CLASSES:
        errors.append("task.json has an unsupported work_class")
    required = ["tasks.md", "evidence/README.md"]
    if work_class == "planned":
        required.extend(["spec.md", "research.md", "plan.md", "kepler.md", "kepler.json", "approval.json", "session-state.md"])
    for relative in required:
        try:
            _package_file(package, relative)
        except ValueError:
            errors.append(f"Missing required artifact: {relative}")
    return errors


def implementation_readiness(project_root: Path, task_id: str) -> dict[str, object]:
    """Read whether the local package may enter implementation; never mutate it."""
    package = package_path(project_root, task_id)
    errors = validate_task(project_root, task_id)
    if errors:
        return {"task_id": require_task_id(task_id), "ready": False, "reasons": errors}
    metadata = _load_json_object(_package_file(package, "task.json"), "task metadata")
    work_class = metadata["work_class"]
    if work_class == "small-bug":
        return {
            "task_id": metadata["id"],
            "work_class": work_class,
            "ready": True,
            "reasons": [],
            "rule": "small-bug uses tasks and evidence without spec or plan",
        }
    reasons: list[str] = []
    workflow = metadata.get("workflow")
    if not isinstance(workflow, dict) or set(workflow) != {"schema_version", "spec_revision", "plan_revision"}:
        reasons.append("task.json must declare workflow revisions")
        workflow = {}
    plan_revision = workflow.get("plan_revision")
    spec_revision = workflow.get("spec_revision")
    if type(spec_revision) is not int or spec_revision < 1:
        reasons.append("task.json workflow.spec_revision must be a positive integer")
    if type(plan_revision) is not int or plan_revision < 1:
        reasons.append("task.json workflow.plan_revision must be a positive integer")
    kepler_path = _package_file(package, "kepler.json")
    kepler = _load_json_object(kepler_path, "Kepler verdict", reasons)
    approval = _load_json_object(_package_file(package, "approval.json"), "approval", reasons)
    current_digests = _artifact_digests(package, _research_baseline_sha256(kepler))
    _validate_kepler_verdict(kepler, spec_revision, plan_revision, current_digests, reasons)
    _validate_approval(approval, spec_revision, plan_revision, current_digests, _sha256_file(kepler_path), reasons, metadata["id"], package)
    return {
        "task_id": metadata["id"],
        "work_class": work_class,
        "ready": not reasons,
        "reasons": reasons,
        "rule": "planned work requires a current Kepler advice verdict and an explicit human or delegated Root decision",
        "decision_source": approval.get("approved_by") if not reasons else None,
    }


def _load_json_object(path: Path, label: str, errors: list[str] | None = None) -> dict[str, object]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_mvp_fields)
    except (OSError, ValueError):
        if errors is not None:
            errors.append(f"{label} must be valid JSON")
            return {}
        raise ValueError(f"{label} must be valid JSON: {path}") from None
    if not isinstance(value, dict):
        if errors is not None:
            errors.append(f"{label} must be a JSON object")
            return {}
        raise ValueError(f"{label} must be a JSON object: {path}")
    return value


def _validate_kepler_verdict(verdict: dict[str, object], spec_revision: object, plan_revision: object, artifact_digests: dict[str, str], reasons: list[str]) -> None:
    required = {"schema_version", "spec_revision", "plan_revision", "verdict", "reviewed_artifacts", "artifact_digests", "out_of_scope_disposition"}
    if set(verdict) != required or type(verdict.get("schema_version")) is not int or verdict["schema_version"] != 1:
        reasons.append("kepler.json must use the declared Kepler verdict shape")
        return
    if type(verdict.get("spec_revision")) is not int or type(verdict.get("plan_revision")) is not int:
        reasons.append("Kepler verdict revisions must be integers")
        return
    if verdict.get("plan_revision") != plan_revision:
        reasons.append("Kepler verdict must review the current plan revision")
    if verdict.get("spec_revision") != spec_revision:
        reasons.append("Kepler verdict must review the current spec revision")
    if verdict.get("verdict") != "advice":
        reasons.append("Kepler must return advice before implementation")
    reviewed = verdict.get("reviewed_artifacts")
    if not isinstance(reviewed, list) or set(reviewed) != {"spec.md", "research.md", "plan.md"}:
        reasons.append("Kepler must review spec.md, research.md, and plan.md")
    if verdict.get("artifact_digests") != artifact_digests:
        reasons.append("Kepler verdict does not match the current spec, research, and plan content")
    disposition = verdict.get("out_of_scope_disposition")
    if disposition not in OUT_OF_SCOPE_DISPOSITIONS:
        reasons.append("Kepler out-of-scope disposition is invalid")
    elif disposition == "amendment-request":
        reasons.append("A requested spec amendment requires a revised plan and fresh Kepler verdict")


def _validate_approval(approval: dict[str, object], spec_revision: object, plan_revision: object, artifact_digests: dict[str, str], kepler_sha256: str, reasons: list[str], task_id: str, package: Path) -> None:
    required = {"schema_version", "spec_revision", "plan_revision", "artifact_digests", "kepler_verdict_sha256", "approved", "approved_by", "approval_method", "approved_at"}
    method = approval.get("approval_method")
    if not isinstance(method, str):
        reasons.append("Planned work requires explicit human approval or a valid delegated Root decision")
        return
    if method in {"agent-attested-chat", "agent-attested-root-chat"}:
        required |= {"task_id", "chat_reference", "expires_at"}
    if method == "agent-attested-root-chat":
        required |= {"grant_id", "grant_sha256"}
    if set(approval) != required or type(approval.get("schema_version")) is not int or approval["schema_version"] != 1:
        reasons.append("approval.json must use the declared approval shape")
        return
    if type(approval.get("spec_revision")) is not int or type(approval.get("plan_revision")) is not int:
        reasons.append("Approval revisions must be integers")
        return
    if approval.get("plan_revision") != plan_revision:
        reasons.append("Approval must apply to the current plan revision")
    if approval.get("spec_revision") != spec_revision:
        reasons.append("Approval must apply to the current spec revision")
    if approval.get("artifact_digests") != artifact_digests or approval.get("kepler_verdict_sha256") != kepler_sha256:
        reasons.append("Approval does not match the current task artifacts and Kepler verdict")
    if (
        approval.get("approved") is not True
        or (approval.get("approved_by"), method) not in (("human", "interactive-terminal"), ("human", "agent-attested-chat"), ("root", "agent-attested-root-chat"))
        or not isinstance(approval.get("approved_at"), str)
    ):
        reasons.append("Planned work requires explicit human approval or a valid delegated Root decision")
    if method in {"agent-attested-chat", "agent-attested-root-chat"}:
        if approval.get("task_id") != task_id or not _valid_chat_reference(approval.get("chat_reference")):
            reasons.append("Chat approval must identify the current task and source chat")
        try:
            approved_at = datetime.fromisoformat(str(approval.get("approved_at")).replace("Z", "+00:00"))
            expires_at = datetime.fromisoformat(str(approval.get("expires_at")).replace("Z", "+00:00"))
            now = datetime.now(timezone.utc)
            if approved_at.tzinfo is None or expires_at.tzinfo is None or approved_at > now or expires_at <= now or expires_at <= approved_at or expires_at - approved_at > timedelta(hours=24):
                raise ValueError
        except (ValueError, OverflowError):
            reasons.append("Chat approval is expired or has invalid validity dates")
    if method == "agent-attested-root-chat":
        try:
            grant, digest = _current_grant(package, task_id)
            if (approval.get("grant_id") != grant["grant_id"] or approval.get("grant_sha256") != digest
                    or approval.get("chat_reference") != grant["root_chat_reference"]
                    or _utc_time(approval.get("approved_at")) < _utc_time(grant["granted_at"])
                    or _utc_time(approval.get("expires_at")) > _utc_time(grant["expires_at"])):
                raise ValueError("Root approval does not match current delegation")
        except (ValueError, OSError):
            reasons.append("Root approval requires a valid current matching delegation")


def approval_preview(project_root: Path, task_id: str) -> dict[str, object]:
    """Show exactly what a human terminal approval would bind, without writing."""
    package = package_path(project_root, task_id)
    errors = validate_task(project_root, task_id)
    if errors:
        raise ValueError("Cannot approve invalid task package: " + "; ".join(errors))
    metadata = _load_json_object(_package_file(package, "task.json"), "task metadata")
    if metadata.get("work_class") != "planned":
        raise ValueError("Only planned work uses the Kepler and human approval gate")
    workflow = metadata.get("workflow")
    if not isinstance(workflow, dict):
        raise ValueError("task.json must declare workflow revisions")
    spec_revision = workflow.get("spec_revision")
    plan_revision = workflow.get("plan_revision")
    kepler_path = _package_file(package, "kepler.json")
    reasons: list[str] = []
    kepler = _load_json_object(kepler_path, "Kepler verdict")
    digests = _artifact_digests(package, _research_baseline_sha256(kepler))
    _validate_kepler_verdict(
        kepler, spec_revision, plan_revision, digests, reasons
    )
    if reasons:
        raise ValueError("Cannot approve planned work: " + "; ".join(reasons))
    grant_preview = delegation_preview(project_root, task_id)
    return {
        "task_id": metadata.get("id"),
        "spec_revision": spec_revision,
        "plan_revision": plan_revision,
        "artifact_digests": digests,
        "kepler_verdict_sha256": _sha256_file(kepler_path),
        "approval_path": str(_package_file(package, "approval.json")),
        "delegation": grant_preview,
        "prompt": "Present this exact reviewed package for an explicit owner or validly delegated Root decision.",
    }


def approve_planned_task(project_root: Path, task_id: str, confirmation: str, reviewed_kepler_sha256: str) -> Path:
    """Persist one human terminal confirmation for the exact Kepler-reviewed package."""
    preview = approval_preview(project_root, task_id)
    current_sha256 = preview["kepler_verdict_sha256"]
    if reviewed_kepler_sha256 != current_sha256:
        raise ValueError("The reviewed package changed after preview; inspect the new preview and confirm it again")
    expected = f"approve {preview['task_id']} {current_sha256}"
    if confirmation.strip() not in {"yes", expected}:
        raise ValueError("Approval was not confirmed. Review the exact preview and type yes.")
    approval: dict[str, object] = {
        "schema_version": 1,
        "spec_revision": preview["spec_revision"],
        "plan_revision": preview["plan_revision"],
        "artifact_digests": preview["artifact_digests"],
        "kepler_verdict_sha256": preview["kepler_verdict_sha256"],
        "approved": True,
        "approved_by": "human",
        "approval_method": "interactive-terminal",
        "approved_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
    }
    path = Path(str(preview["approval_path"]))
    _write_json_atomic(path, approval)
    return path


def attest_chat_approval(project_root: Path, task_id: str, reviewed_kepler_sha256: str, chat_reference: str) -> Path:
    """Record an agent assertion, not a verified or signed owner identity."""
    if not isinstance(chat_reference, str) or not chat_reference.strip() or len(chat_reference) > 256 or any(c in chat_reference for c in "\r\n"):
        raise ValueError("A short source chat reference is required")
    preview = approval_preview(project_root, task_id)
    if reviewed_kepler_sha256 != preview["kepler_verdict_sha256"]:
        raise ValueError("The reviewed package changed after preview; inspect and approve it again")
    now = datetime.now(timezone.utc).replace(microsecond=0)
    approval = {
        "schema_version": 1, "task_id": preview["task_id"],
        "spec_revision": preview["spec_revision"], "plan_revision": preview["plan_revision"],
        "artifact_digests": preview["artifact_digests"], "kepler_verdict_sha256": preview["kepler_verdict_sha256"],
        "approved": True, "approved_by": "human", "approval_method": "agent-attested-chat",
        "chat_reference": chat_reference.strip(),
        "approved_at": now.isoformat().replace("+00:00", "Z"),
        "expires_at": (now + timedelta(hours=24)).isoformat().replace("+00:00", "Z"),
    }
    path = Path(str(preview["approval_path"]))
    _write_json_atomic(path, approval)
    return path


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


_GRANT_FIELDS = {"schema_version", "task_id", "grant_id", "granted_by", "delegated_to", "authority", "owner_chat_reference", "root_chat_reference", "granted_at", "expires_at", "status"}


def _valid_chat_reference(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and value == value.strip() and len(value) <= 256 and not any(c in value for c in "\r\n")


def _utc_time(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("Timestamp must be a UTC string")
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None or result.utcoffset() != timedelta(0):
        raise ValueError("Timestamp must be UTC")
    return result


def _read_grant(package: Path, task_id: str) -> tuple[dict[str, object], str]:
    path = _package_file(package, "delegation.json")
    try:
        raw = path.read_bytes()
        grant = json.loads(raw, object_pairs_hook=_unique_mvp_fields)
        if not isinstance(grant, dict) or set(grant) != _GRANT_FIELDS or type(grant["schema_version"]) is not int or grant["schema_version"] != 1:
            raise ValueError("Invalid delegation shape")
        if grant["task_id"] != task_id or grant["granted_by"] != "human" or grant["delegated_to"] != "root" or grant["authority"] != "approve-reviewed-plan":
            raise ValueError("Invalid delegation authority")
        if not isinstance(grant["grant_id"], str) or str(uuid.UUID(grant["grant_id"])) != grant["grant_id"]:
            raise ValueError("Invalid delegation ID")
        if not _valid_chat_reference(grant["owner_chat_reference"]) or not _valid_chat_reference(grant["root_chat_reference"]) or grant["status"] not in ("active", "revoked"):
            raise ValueError("Invalid delegation source or status")
        start, end = _utc_time(grant["granted_at"]), _utc_time(grant["expires_at"])
        if end <= start or end - start > timedelta(days=7):
            raise ValueError("Invalid delegation duration")
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        raise ValueError("Invalid delegation evidence") from None
    return grant, hashlib.sha256(raw).hexdigest()


def _current_grant(package: Path, task_id: str) -> tuple[dict[str, object], str]:
    grant, digest = _read_grant(package, task_id)
    now = datetime.now(timezone.utc)
    if grant["status"] != "active" or not _utc_time(grant["granted_at"]) <= now < _utc_time(grant["expires_at"]):
        raise ValueError("Delegation is inactive, expired or not yet valid")
    return grant, digest


def delegation_preview(project_root: Path, task_id: str) -> dict[str, object]:
    package = package_path(project_root, task_id)
    errors = validate_task(project_root, task_id)
    if errors or _load_json_object(_package_file(package, "task.json"), "task metadata").get("work_class") != "planned":
        raise ValueError("Delegation requires a valid planned task")
    path = package / "delegation.json"
    if not path.exists() and not path.is_symlink():
        return {"task_id": task_id, "authority": "approve-reviewed-plan", "state": "absent", "agent_attested": True}
    try:
        grant, digest = _read_grant(package, task_id)
        try:
            _current_grant(package, task_id)
            state = "active"
        except ValueError:
            state = "revoked" if grant["status"] == "revoked" else ("expired" if _utc_time(grant["expires_at"]) <= datetime.now(timezone.utc) else "not-yet-valid")
        return {"task_id": task_id, "authority": "approve-reviewed-plan", "state": state, "grant_id": grant["grant_id"], "grant_sha256": digest, "grant": grant, "agent_attested": True}
    except ValueError:
        return {"task_id": task_id, "authority": "approve-reviewed-plan", "state": "invalid", "agent_attested": True}


def attest_root_delegation(project_root: Path, task_id: str, owner_chat_reference: str, root_chat_reference: str) -> dict[str, object]:
    if not _valid_chat_reference(owner_chat_reference) or not _valid_chat_reference(root_chat_reference):
        raise ValueError("Actual owner and Root source chat references are required")
    preview = delegation_preview(project_root, task_id)
    if preview["state"] not in {"absent", "revoked", "expired"}:
        raise ValueError("Active or invalid delegation cannot be overwritten")
    now = datetime.now(timezone.utc).replace(microsecond=0)
    grant = {"schema_version": 1, "task_id": task_id, "grant_id": str(uuid.uuid4()), "granted_by": "human", "delegated_to": "root", "authority": "approve-reviewed-plan", "owner_chat_reference": owner_chat_reference, "root_chat_reference": root_chat_reference, "granted_at": now.isoformat().replace("+00:00", "Z"), "expires_at": (now + timedelta(days=7)).isoformat().replace("+00:00", "Z"), "status": "active"}
    _write_json_atomic(package_path(project_root, task_id) / "delegation.json", grant)
    return delegation_preview(project_root, task_id)


def revoke_root_delegation(project_root: Path, task_id: str, grant_id: str, owner_chat_reference: str) -> dict[str, object]:
    package = package_path(project_root, task_id)
    grant, _ = _current_grant(package, task_id)
    if grant["grant_id"] != grant_id or grant["owner_chat_reference"] != owner_chat_reference:
        raise ValueError("Grant ID or owner source does not match the current delegation")
    grant["status"] = "revoked"
    _write_json_atomic(package / "delegation.json", grant)
    return delegation_preview(project_root, task_id)


def attest_root_approval(project_root: Path, task_id: str, reviewed_kepler_sha256: str, grant_id: str, grant_sha256: str, root_chat_reference: str) -> Path:
    preview = approval_preview(project_root, task_id)
    grant, digest = _current_grant(package_path(project_root, task_id), task_id)
    if (reviewed_kepler_sha256 != preview["kepler_verdict_sha256"] or grant_id != grant["grant_id"] or grant_sha256 != digest or root_chat_reference != grant["root_chat_reference"]):
        raise ValueError("Reviewed package or delegation changed, or Root source does not match")
    now = datetime.now(timezone.utc).replace(microsecond=0)
    expiry = min(now + timedelta(hours=24), _utc_time(grant["expires_at"]))
    approval = {"schema_version": 1, "task_id": task_id, "spec_revision": preview["spec_revision"], "plan_revision": preview["plan_revision"], "artifact_digests": preview["artifact_digests"], "kepler_verdict_sha256": preview["kepler_verdict_sha256"], "approved": True, "approved_by": "root", "approval_method": "agent-attested-root-chat", "chat_reference": root_chat_reference, "approved_at": now.isoformat().replace("+00:00", "Z"), "expires_at": expiry.isoformat().replace("+00:00", "Z"), "grant_id": grant_id, "grant_sha256": digest}
    path = Path(str(preview["approval_path"]))
    _write_json_atomic(path, approval)
    return path
