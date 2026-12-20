from __future__ import annotations

import errno
import hashlib
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
from typing import Any, Callable

from .environment import Environment


MEMORY_PATH = ".agent-fabric/memory.db"
MEMORY_SIDECARS = tuple(MEMORY_PATH + suffix for suffix in ("-journal", "-wal", "-shm"))


def _git(
    project: Path, environment: Environment, *arguments: str,
    data: bytes | None = None, allowed: tuple[int, ...] = (0,),
    timeout: float = 30,
) -> bytes:
    git = shutil.which("git")
    if git is None:
        raise ValueError("Git is required to inspect the target repository")
    command = [git, "-C", str(project), "-c", "core.quotePath=false", *arguments]
    if environment.bash_path:
        command = [environment.bash_path, "-c", 'exec "$@"', "fabric", *command]
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update({"GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C", "MSYS2_ARG_CONV_EXCL": "*"})
    try:
        result = subprocess.run(
            command, input=data, env=env, capture_output=True, check=False, timeout=timeout,
        )
    except subprocess.TimeoutExpired as error:
        raise ValueError(f"Git timed out while inspecting the target ({arguments[0]})") from error
    if result.returncode not in allowed:
        message = result.stderr.decode("utf-8", "replace").strip()
        raise ValueError(f"Git could not inspect the target ({arguments[0]}): {message}")
    return result.stdout


def _git_path(project: Path, environment: Environment, option: str) -> Path:
    args = option.split()
    value = _git(project, environment, "rev-parse", "--path-format=absolute", *args)
    path = Path(os.fsdecode(value.rstrip(b"\r\n")))
    if not path.is_absolute():
        raise ValueError(f"Git returned an ambiguous location for {option}")
    return path


def _ignore_matches(project: Path, environment: Environment, paths: list[str]) -> dict[str, tuple[str, str]]:
    if not paths:
        return {}
    data = b"".join(os.fsencode(path) + b"\0" for path in paths)
    output = _git(
        project, environment, "check-ignore", "--stdin", "-z", "-v",
        "--no-index", "--non-matching", data=data, allowed=(0, 1),
    )
    fields = output.split(b"\0")
    if len(fields) != len(paths) * 4 + 1 or fields[-1]:
        raise ValueError("Git returned an incomplete set of ignore observations")
    matches: dict[str, tuple[str, str]] = {}
    for offset, expected in enumerate(paths):
        source, _, pattern, path = map(os.fsdecode, fields[offset * 4:offset * 4 + 4])
        if path != expected:
            raise ValueError("Git returned an unexpected ignore path")
        matches[path] = (source, pattern)
    return matches


def _exclude_bytes(path: Path) -> bytes | None:
    # A submodule can place its metadata outside its worktree. Validate the
    # Git-reported location and never follow links within that metadata path.
    from .project_install import _check_path

    cursor = path.parent
    if not os.path.lexists(cursor):
        cursor = cursor.parent
    if not stat.S_ISDIR(_check_path(cursor, owned=True).st_mode):
        raise ValueError(f"Git exclusion parent must be an ordinary directory: {cursor}")
    if not os.path.lexists(path):
        return None
    info = _check_path(path, owned=True)
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Git exclusion file must be an ordinary file: {path}")
    return path.read_bytes()


def _conflicts(index_paths: set[str], generated: list[str]) -> list[str]:
    roots = [path.rstrip("/").casefold() for path in generated]
    return sorted(
        path for path in index_paths if any(
            path.casefold() == root
            or path.casefold().startswith(root + "/")
            or root.startswith(path.casefold() + "/")
            for root in roots
        )
    )


def _anchored_rule(path: str) -> str:
    if any(char in path for char in "\x00\r\n"):
        raise ValueError("Git ignore rules cannot safely represent a path containing NUL or a newline")
    return "/" + "".join("\\" + char if char in "\\[]*? " else char for char in path)


def _require_unshared_exclude(project: Path, environment: Environment) -> None:
    """Retain the linked-worktree guard at the point of a Git mutation.

    This is an observation, not a lease: callers still need the documented
    offline window to prevent a concurrent worktree change.
    """
    git_dir = _git_path(project, environment, "--git-dir")
    common = _git_path(project, environment, "--git-common-dir")
    worktrees = _git(project, environment, "worktree", "list", "--porcelain", "-z")
    count = sum(field.startswith(b"worktree ") for field in worktrees.split(b"\0"))
    if git_dir != common or count != 1:
        exclude = _git_path(project, environment, "--git-path info/exclude")
        raise ValueError(f"Cannot change exclusions shared by linked worktrees: {exclude}")


def _worktree_roots(project: Path, environment: Environment) -> list[Path]:
    """Read all registered worktrees, rejecting incomplete or unsafe entries."""
    raw = _git(project, environment, "worktree", "list", "--porcelain", "-z")
    entries = raw.split(b"\0\0")
    roots: list[Path] = []
    aliases: set[str] = set()
    for entry in entries:
        fields = [field for field in entry.split(b"\0") if field]
        if not fields:
            continue
        if not fields[0].startswith(b"worktree ") or any(
            field == b"bare" or field.startswith(b"prunable") for field in fields[1:]
        ):
            raise ValueError("Cannot inspect a bare or prunable linked worktree")
        root = Path(os.fsdecode(fields[0][9:]))
        try:
            resolved = root.resolve(strict=True)
        except OSError as error:
            raise ValueError(f"Linked worktree is inaccessible: {root}") from error
        if not resolved.is_dir() or _git_path(resolved, environment, "--show-toplevel") != resolved:
            raise ValueError(f"Linked worktree identity is ambiguous: {root}")
        name = os.path.normcase(str(resolved))
        if name in aliases:
            raise ValueError(f"Linked worktree aliases another worktree: {root}")
        aliases.add(name)
        roots.append(resolved)
    if project.resolve() not in roots or not roots:
        raise ValueError("Git worktree list is incomplete")
    return sorted(roots, key=lambda p: os.path.normcase(str(p)))


def _affected_worktree_paths(root: Path, paths: list[str]) -> list[str]:
    """Enumerate affected entries without following symlinks or junctions."""
    candidates: set[str] = set(paths)
    visited: dict[str, str] = {}

    def visit(relative: str) -> None:
        key = relative.casefold()
        if key in visited and visited[key] != relative:
            raise ValueError(f"Case-colliding affected paths: {root / relative}")
        if key in visited:
            return
        visited[key] = relative
        path = root / relative
        try:
            info = path.lstat()
        except FileNotFoundError:
            return
        except OSError as error:
            raise ValueError(f"Cannot inspect affected worktree path: {path}") from error
        candidates.add(relative)
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0):
            raise ValueError(f"Cannot safely traverse an affected link: {path}")
        if stat.S_ISDIR(info.st_mode):
            try:
                with os.scandir(path) as iterator:
                    entries = list(iterator)
            except OSError as error:
                raise ValueError(f"Cannot traverse affected worktree directory: {path}") from error
            folded = [entry.name.casefold() for entry in entries]
            if len(folded) != len(set(folded)):
                raise ValueError(f"Case-colliding worktree entries: {path}")
            for entry in entries:
                visit(relative.rstrip("/") + "/" + entry.name)
        elif not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Unsupported affected worktree entry: {path}")

    for relative in paths:
        parts = relative.strip("/").split("/")
        for end in range(1, len(parts) + 1):
            parent = root.joinpath(*parts[:end])
            if parent.is_symlink() or (os.path.lexists(parent) and getattr(parent.lstat(), "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
                raise ValueError(f"Cannot inspect a path below a worktree link: {parent}")
        visit(relative.rstrip("/"))
    return sorted(candidates)


def _ignore_with_gitdir(root: Path, environment: Environment, paths: list[str], gitdir: Path | None = None) -> dict[str, str]:
    prefix = (f"--git-dir={gitdir}", f"--work-tree={root}") if gitdir else ()
    data = b"".join(os.fsencode(path) + b"\0" for path in paths)
    output = _git(root, environment, *prefix, "check-ignore", "--stdin", "-z", "-v", "--no-index", "--non-matching", data=data, allowed=(0, 1))
    fields = output.split(b"\0")
    if len(fields) != len(paths) * 4 + 1 or fields[-1]:
        raise ValueError("Git returned incomplete worktree ignore evidence")
    result: dict[str, str] = {}
    for position, expected in enumerate(paths):
        _, _, pattern, actual = map(os.fsdecode, fields[position * 4:position * 4 + 4])
        if actual != expected:
            raise ValueError("Git returned unexpected worktree ignore evidence")
        result[expected] = pattern
    return result


def _worktree_observation(root: Path, environment: Environment, paths: list[str]) -> dict[str, Any]:
    """Record relevant existing entries and effective Git decisions."""
    candidates = _affected_worktree_paths(root, paths)
    entries: dict[str, Any] = {}
    ignore_files: set[Path] = {root / ".gitignore"}
    for relative in candidates:
        path = root / relative
        try:
            info = path.lstat()
        except FileNotFoundError:
            entries[relative] = None
        else:
            entries[relative] = [info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns]
        current = path.parent
        while current != root.parent:
            ignore_files.add(current / ".gitignore")
            if current == root:
                break
            current = current.parent
        if path.is_dir():
            ignore_files.add(path / ".gitignore")
    ignores: dict[str, str | None] = {}
    for path in sorted(ignore_files):
        if not os.path.lexists(path):
            ignores[str(path.relative_to(root))] = None
            continue
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
            raise ValueError(f"Cannot safely inspect ignore rules: {path}")
        ignores[str(path.relative_to(root))] = hashlib.sha256(path.read_bytes()).hexdigest()
    index = _git_path(root, environment, "--git-path index")
    index_digest = hashlib.sha256(index.read_bytes()).hexdigest() if index.exists() else None
    configured = _git(root, environment, "config", "--path", "--get", "core.excludesFile", allowed=(0, 1)).rstrip(b"\r\n")
    global_exclude = Path(os.fsdecode(configured)) if configured else Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))) / "git" / "ignore"
    if not global_exclude.is_absolute():
        global_exclude = root / global_exclude
    if os.path.lexists(global_exclude):
        info = global_exclude.lstat()
        if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
            raise ValueError(f"Cannot safely inspect global exclusion file: {global_exclude}")
        global_digest = hashlib.sha256(global_exclude.read_bytes()).hexdigest()
    else:
        global_digest = None
    identity = root.stat()
    return {
        "root": str(root), "identity": [identity.st_dev, identity.st_ino, identity.st_mode],
        "config_sha256": hashlib.sha256(_git(root, environment, "config", "--list", "--null")).hexdigest(),
        "index_sha256": index_digest, "global_exclude": str(global_exclude),
        "global_exclude_sha256": global_digest, "entries": entries, "ignore_files": ignores,
        "decisions": _ignore_with_gitdir(root, environment, candidates),
    }


def _shared_observation(project: Path, environment: Environment, paths: list[str], reserved: tuple[str, ...] = ()) -> dict[str, Any]:
    roots = _worktree_roots(project, environment)
    common = _git_path(project, environment, "--git-common-dir")
    if any(_git_path(root, environment, "--git-common-dir") != common for root in roots):
        raise ValueError("Linked worktree common directory changed")
    siblings = [root for root in roots if root != project]
    observations = []
    for root in siblings:
        indexed = _git(root, environment, "ls-files", "--cached", "--full-name", "-z")
        staged = _git(root, environment, "diff", "--cached", "--name-only", "--no-renames", "--no-ext-diff", "--no-relative", "-z")
        conflicts = _conflicts({os.fsdecode(item) for item in (indexed + staged).split(b"\0") if item}, [*paths, *reserved])
        if conflicts:
            raise ValueError(f"Sibling worktree has tracked or staged generated paths: {root}")
        observations.append(_worktree_observation(root, environment, paths))
    return {"roots": [str(root) for root in roots], "siblings": observations}


def _shared_exclude_evidence(project: Path, environment: Environment, paths: list[str], rules: list[str], content: bytes | None, reserved: tuple[str, ...] = ()) -> dict[str, Any]:
    """Predict sibling decisions in an isolated Git directory, failing closed."""
    before = _shared_observation(project, environment, paths, reserved)
    common = _git_path(project, environment, "--git-common-dir")
    config = common / "config"
    if not config.is_file() or config.is_symlink():
        raise ValueError("Git common config is not an ordinary file")
    config_bytes = config.read_bytes()
    base = content or b""
    newline = b"\r\n" if b"\r\n" in base else b"\n"
    if base and not base.endswith(b"\n"):
        base += newline
    replacement = base + newline.join(os.fsencode(line) for line in ["# AI Agent Fabric project installation", *rules]) + newline
    after = {"roots": before["roots"], "siblings": []}
    with tempfile.TemporaryDirectory(prefix="fabric-git-preview-") as directory:
        shadow = Path(directory) / "git"
        _git(project, environment, "init", "--bare", "--template=", str(shadow))
        (shadow / "config").write_bytes(config_bytes)
        (shadow / "info").mkdir(exist_ok=True)
        (shadow / "info" / "exclude").write_bytes(content or b"")
        for observation in before["siblings"]:
            root = Path(observation["root"])
            gitdir = _git_path(root, environment, "--git-dir")
            if (gitdir / "config.worktree").exists():
                raise ValueError("Worktree-specific Git config cannot be safely shadowed")
            shadow_config = _git(root, environment, f"--git-dir={shadow}", f"--work-tree={root}", "config", "--list", "--null")
            if hashlib.sha256(shadow_config).hexdigest() != observation["config_sha256"]:
                raise ValueError("Shadow Git configuration does not match the worktree")
            candidates = list(observation["entries"])
            if _ignore_with_gitdir(root, environment, candidates, shadow) != observation["decisions"]:
                raise ValueError("Shadow Git ignore decisions do not match the worktree")
            if any(pattern.startswith("!") for pattern in observation["decisions"].values()):
                raise ValueError("A sibling worktree has an explicit negated ignore rule")
            (shadow / "info" / "exclude").write_bytes(replacement)
            predicted = _ignore_with_gitdir(root, environment, candidates, shadow)
            for candidate, pattern in predicted.items():
                old = observation["decisions"][candidate]
                if observation["entries"][candidate] is not None and not old and pattern and not pattern.startswith("!"):
                    raise ValueError(f"Shared exclusion would hide sibling content: {root / candidate}")
            updated = dict(observation)
            updated["decisions"] = predicted
            after["siblings"].append(updated)
            (shadow / "info" / "exclude").write_bytes(content or b"")
    if _shared_observation(project, environment, paths, reserved) != before:
        raise ValueError("Linked worktrees changed during Git preview")
    return {"pre": before, "post": after, "future_paths_affected": True}


def project_git_plan(
    project: Path, environment: Environment, paths: list[str], *,
    new_contracts: tuple[str, ...] = (), reserved: tuple[str, ...] = (), allow_shared: bool = False,
) -> dict[str, Any]:
    """Preview anchored worktree exclusions without writing Git metadata."""
    markers = (project / ".git", *(parent / ".git" for parent in project.parents))
    if not any(os.path.lexists(path) for path in markers):
        if shutil.which("git") and _git(
            project, environment, "rev-parse", "--is-bare-repository", allowed=(0, 128),
        ).strip() == b"true":
            raise ValueError("A Git worktree is required; target is a bare repository")
        return {
            "status": "not-a-git-worktree", "paths": paths, "new_contracts": new_contracts,
            "reserved": reserved,
        }
    if _git_path(project, environment, "--show-toplevel") != project:
        raise ValueError("Git installation target must be the repository worktree root")
    common = _git_path(project, environment, "--git-common-dir")
    exclude = _git_path(project, environment, "--git-path info/exclude")
    if exclude != common / "info" / "exclude":
        raise ValueError("Git returned an unexpected local exclusion path")
    content = _exclude_bytes(exclude)
    if content is not None and b"\0" in content:
        raise ValueError(f"Git exclusion file contains a NUL byte: {exclude}")
    index = _git(project, environment, "ls-files", "--cached", "--full-name", "-z")
    staged = _git(
        project, environment, "diff", "--cached", "--name-only", "--no-renames",
        "--no-ext-diff", "--no-relative", "-z",
    )
    indexed_paths = {os.fsdecode(part) for part in (index + staged).split(b"\0") if part}
    changed = _conflicts(indexed_paths, [*paths, *reserved])
    if changed:
        raise ValueError(f"Tracked or staged generated paths require owner review: {', '.join(changed)}")
    changed_contracts = _conflicts(indexed_paths, list(new_contracts))
    if changed_contracts:
        raise ValueError(f"Tracked or staged project contracts cannot be recreated: {', '.join(changed_contracts)}")
    matches = _ignore_matches(project, environment, paths)
    rules: list[str] = []
    for path, (source, pattern) in matches.items():
        if pattern and not pattern.startswith("!"):
            continue
        if pattern.startswith("!"):
            raise ValueError(f"A user rule in {source} keeps a generated path visible: {path}")
        rules.append(_anchored_rule(path))
    shared = None
    if rules:
        if allow_shared and len(_worktree_roots(project, environment)) > 1:
            shared = _shared_exclude_evidence(project, environment, paths, rules, content, reserved)
        else:
            _require_unshared_exclude(project, environment)
    result = {
        "status": "append" if rules else "already-covered",
        "exclude": str(exclude),
        "exclude_sha256": hashlib.sha256(content).hexdigest() if content is not None else None,
        "paths": paths,
        "new_contracts": new_contracts,
        "reserved": reserved,
        "matches": matches,
        "rules": rules,
    }
    if shared is not None:
        result["shared_worktrees"] = shared
    return result


def _sync_directory(directory: Path) -> None:
    """Persist directory entries where the host filesystem supports fsync."""
    if os.name == "nt":
        return
    unsupported = {errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP}
    try:
        descriptor = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError as error:
        if error.errno in unsupported:
            return
        raise
    try:
        try:
            os.fsync(descriptor)
        except OSError as error:
            if error.errno not in unsupported:
                raise
    finally:
        os.close(descriptor)


def _replace_excludes(
    exclude: Path, previous: bytes | None, replacement: bytes | None,
    verify: Callable[[], None],
) -> None:
    lock = exclude.with_name("exclude.lock")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(lock, flags, 0o600), "wb") as stream:
        lock_stat = os.fstat(stream.fileno())
        published = False
        try:
            if replacement is not None:
                stream.write(replacement)
                stream.flush()
                os.fsync(stream.fileno())
                if previous is not None:
                    os.chmod(lock, stat.S_IMODE(exclude.stat().st_mode))
            verify()
            if _exclude_bytes(exclude) != previous:
                raise ValueError("Git exclusion file changed during apply")
            # Close before replacing on Windows.
            stream.close()
            if not os.path.samestat(lock_stat, lock.lstat()):
                raise ValueError("Git exclusion lock ownership changed")
            if replacement is None:
                exclude.unlink()
                _sync_directory(exclude.parent)
            else:
                os.replace(lock, exclude)
                published = True
                _sync_directory(exclude.parent)
        finally:
            if not published:
                stream.close()
                try:
                    current = lock.lstat()
                except FileNotFoundError:
                    current = None
                if current is not None and os.path.samestat(lock_stat, current):
                    lock.unlink()
                    _sync_directory(exclude.parent)


def apply_project_git_plan(
    project: Path, environment: Environment, plan: dict[str, Any], *,
    verify_ownership: Callable[[], None] = lambda: None,
) -> None:
    def current_plan() -> dict[str, Any]:
        return project_git_plan(
            project, environment, plan["paths"],
            new_contracts=plan["new_contracts"], reserved=plan["reserved"],
        )

    def verify_preview() -> None:
        if current_plan() != plan:
            raise ValueError("Git exclusion preview changed; review a fresh preview")
        verify_ownership()

    verify_preview()
    if plan["status"] != "append":
        return
    exclude = Path(plan["exclude"])
    exclude.parent.mkdir(exist_ok=True)
    content = _exclude_bytes(exclude)
    expected = plan["exclude_sha256"]
    if (hashlib.sha256(content).hexdigest() if content is not None else None) != expected:
        raise ValueError("Git exclusion file changed; review a fresh preview")
    base = content or b""
    newline = b"\r\n" if b"\r\n" in base else b"\n"
    if base and not base.endswith(b"\n"):
        base += newline
    block = ["# AI Agent Fabric project installation", *plan["rules"]]
    replacement = base + newline.join(os.fsencode(line) for line in block) + newline
    _replace_excludes(exclude, content, replacement, verify_preview)
    try:
        if current_plan()["status"] != "already-covered":
            raise ValueError("Git exclusions are not effective for all generated paths")
        verify_ownership()
    except (OSError, ValueError) as error:
        try:
            _replace_excludes(exclude, replacement, content, lambda: None)
        except (OSError, ValueError) as rollback_error:
            raise ValueError(
                f"Git exclusion verification failed ({error}); inspect {exclude} because its "
                f"original contents could not be restored safely: {rollback_error}"
            ) from rollback_error
        raise ValueError(f"Git exclusion verification failed; original exclusions restored: {error}") from error
