"""Acquire and bind an official source snapshot without importing its code."""
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
import hashlib
from io import BytesIO
import os
from pathlib import Path
import stat
import unicodedata
import zipfile
import zlib

from . import distribution
from .official_cache import cache_root, check_private, require_anchored_cache
from .official_release import (
    DIGEST, GitHub, MAX_ARCHIVE, META, REPO_ID, UpdateReadBudget, asset_pair, decoded, encoded, official_repository,
    require, sha256, stable_rows, tag_version, verify_release,
)
from .project_install import _check_path, _portable_component, checked_directory

MAX_FILES = 12000
MAX_EXPANDED = 192 * 1024 * 1024
PRODUCER_RUNTIME = "_producer-runtime/"
MANIFEST = "release-manifest.json"
_ISSUER = object()


def source_inventory(source):
    assets = distribution._load_source_declaration(source)["assets"]
    distribution._validate_declared_assets(source, assets)
    result = set()
    for relative in assets:
        root = source / relative
        for path in (root, *root.rglob("*")) if root.is_dir() else (root,):
            info = _check_path(path)
            if stat.S_ISREG(info.st_mode):
                require("__pycache__" not in path.relative_to(source).parts and path.suffix != ".pyc",
                        "Bytecode is not allowed in official source")
                result.add(path.relative_to(source).as_posix())
            else:
                require(stat.S_ISDIR(info.st_mode), "Nonregular declared source")
    return result


def archive_source(archive, destination, *, max_archive=MAX_ARCHIVE, producer=None):
    require(0 < len(archive) <= max_archive, "Official source ZIP size is out of bounds")
    try:
        bundle = zipfile.ZipFile(BytesIO(archive))
    except NotImplementedError:
        raise ValueError("Official ZIP integrity failure: unsupported ZIP feature") from None
    with bundle:
        entries = bundle.infolist()
        require(0 < len(entries) <= MAX_FILES, "Official source ZIP entry count is out of bounds")
        paths, explicit, total = {}, set(), 0
        for entry in entries:
            name = entry.orig_filename
            parts = tuple(name.rstrip("/").split("/"))
            is_dir = entry.is_dir()
            mode = stat.S_IFMT(entry.external_attr >> 16)
            dos = entry.external_attr & 0xffff
            require(name == "/".join(parts) + ("/" if is_dir else "")
                    and all(_portable_component(part) and unicodedata.normalize("NFC", part) == part for part in parts)
                    and len(name) <= 240 and len(parts) <= 24
                    and mode in (0, stat.S_IFDIR if is_dir else stat.S_IFREG)
                    and not (dos & 0x408) and (not dos & 0x10 or is_dir)
                    and not entry.flag_bits & 1 and name not in explicit
                    and entry.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                    and (not is_dir or entry.file_size == 0), "Unsafe official ZIP entry")
            explicit.add(name)
            total += entry.file_size
            require(total <= MAX_EXPANDED and entry.file_size <= MAX_ARCHIVE, "Official ZIP expansion exceeds bounds")
            for depth in range(1, len(parts) + 1):
                key = tuple(part.casefold() for part in parts[:depth])
                identity = parts[:depth], depth != len(parts) or is_dir
                require(paths.setdefault(key, identity) == identity, "Colliding official ZIP paths")
        def copy(entry, write):
            try:
                with bundle.open(entry) as origin:
                    remaining = entry.file_size
                    while remaining:
                        data = origin.read(min(remaining, 1024 * 1024))
                        require(data, "Truncated official ZIP member")
                        write(data)
                        remaining -= len(data)
                    require(not origin.read(1), "Oversized official ZIP member")
            except zlib.error:
                raise ValueError("Official ZIP integrity failure: malformed DEFLATE member") from None
            except NotImplementedError:
                raise ValueError("Official ZIP integrity failure: unsupported ZIP feature") from None
        if producer is not None:
            # Consume the original runtime as data, never extracting it into the
            # source stage or importing anything from it.
            for entry in entries:
                name = entry.filename.removeprefix(PRODUCER_RUNTIME)
                if name == entry.filename:
                    continue
                require(not entry.is_dir(), "Unexpected directory member in original producer runtime proof")
                if name == MANIFEST:
                    require(entry.file_size <= 8 * 1024 * 1024, "Producer manifest exceeds its size bound")
                    buffer = BytesIO()
                    copy(entry, buffer.write)
                    producer[name] = buffer.getvalue()
                else:
                    digest = hashlib.sha256()
                    copy(entry, digest.update)
                    producer[name] = digest.hexdigest()
            entries = [entry for entry in entries if not entry.filename.startswith(PRODUCER_RUNTIME)]
            paths = {key: item for key, item in paths.items()
                     if not (item[0][0] == PRODUCER_RUNTIME[:-1] and (len(item[0]) > 1 or item[1]))}
        if not isinstance(destination, Path):
            children = {}
            for parts, is_dir in paths.values():
                children.setdefault(parts[:-1], []).append((parts, is_dir))
            members = {entry.filename: entry for entry in entries}

            def extract(parent, prefix):
                for parts, is_dir in children.get(prefix, ()):
                    name = parts[-1]
                    if is_dir:
                        with parent.child(name, create=True, exclusive=True) as child:
                            extract(child, parts)
                    else:
                        with parent.member(name) as file:
                            copy(members["/".join(parts)], file.write)
                parent.sync()

            extract(destination, ())
        else:
            # Only the workflow's private staging and isolated ZIP fixtures use paths.
            for parts, is_dir in paths.values():
                if is_dir:
                    destination.joinpath(*parts).mkdir(mode=0o700, exist_ok=True)
            for entry in entries:
                if not entry.is_dir():
                    with (destination / entry.filename).open("xb") as file:
                        copy(entry, file.write)
                        file.flush()
                        os.fsync(file.fileno())
    return {entry.filename for entry in entries if not entry.is_dir()}


def check_source(source, identity, *, private=False, anchor=None):
    require(checked_directory(source, owned=True) == source, "Official stage moved")
    if anchor is not None:
        require(anchor.path == source, "Official source differs from the held cache directory")
        anchor.verify()
    if private and os.name == "nt":
        require(anchor is not None, "Windows official source requires a held directory")
        anchor.verify_tree()
    declared = source_inventory(source)
    parents = {parent.relative_to(source).as_posix() for name in declared
               for parent in (source / name).parents if parent != source and parent.is_relative_to(source)}
    actual_files, actual_dirs = set(), set()
    if private and os.name != "nt":
        check_private(source, source.lstat())
    for path in source.rglob("*"):
        info = _check_path(path, owned=True)
        if private and os.name != "nt":
            check_private(path, info)
        inventory = actual_dirs if stat.S_ISDIR(info.st_mode) else actual_files
        inventory.add(path.relative_to(source).as_posix())
    require(declared == actual_files and parents == actual_dirs, "Official stage contains undeclared paths")
    version = identity["version"]
    require(distribution._source_version(source) == version and
            distribution.release_source_digest(source) == identity["source_sha256"],
            "Official declared source digest or version mismatch")
    if anchor is not None:
        anchor.verify()
    return declared


def unpack_package(archive, destination, identity):
    producer = {}
    try:
        received = archive_source(archive, destination, producer=producer)
    except zipfile.BadZipFile:
        raise ValueError("Official ZIP integrity failure: invalid archive or member") from None
    manifest_bytes = producer.pop(MANIFEST, None)
    require(manifest_bytes is not None, "Official archive lacks original producer runtime manifest proof")
    require(sha256(manifest_bytes) == identity["runtime_manifest_sha256"],
            "Original producer runtime manifest digest mismatch")
    manifest = decoded(manifest_bytes)
    require(isinstance(manifest, dict) and set(manifest) == {"schema_version", "version", "created_at", "memory", "files"}
            and type(manifest["schema_version"]) is int and manifest["schema_version"] == 2
            and manifest["version"] == identity["version"]
            and isinstance(manifest["created_at"], str) and manifest["created_at"],
            "Invalid original producer runtime manifest")
    memory = manifest["memory"]
    require(isinstance(memory, dict) and set(memory) == {"schema_version", "minimum_compatible"}
            and all(type(value) is int and value >= 0 for value in memory.values())
            and memory["minimum_compatible"] <= memory["schema_version"],
            "Invalid original producer runtime memory contract")
    require(producer and manifest["files"] == producer,
            "Original producer runtime file set or file digests mismatch")
    anchor = None if isinstance(destination, Path) else destination
    source = destination if anchor is None else anchor.path
    require(received == check_source(source, identity, private=anchor is not None, anchor=anchor),
            "Official ZIP differs from declared inventory")


@dataclass(frozen=True)
class OfficialStage:
    project: Path
    source: Path
    receipt: str | None
    directory_identity: tuple[int, int]
    _identity: bytes
    _issuer: object = field(repr=False)
    _anchor: object = field(repr=False)

    def verify(self, project, source):
        require(self._issuer is _ISSUER and project == self.project and source == self.source,
                "Official stage scope or issuer mismatch")
        self._anchor.verify()
        info = self._anchor.identity
        actual = info if os.name == "nt" else (info.st_dev, info.st_ino)
        require(actual == self.directory_identity, "Official source stage was replaced")
        identity = decoded(self._identity)
        check_source(source, identity, private=True, anchor=self._anchor)
        return identity


def latest_candidate(api):
    rows = list(api.pages("releases"))
    stable = dict(stable_rows(rows))
    excluded = []
    for row in rows:
        number = tag_version(row["tag_name"])
        if number not in stable or stable[number]["id"] != row["id"]:
            excluded.append({"release_id": row["id"], "tag": row["tag_name"],
                             "reason": "not a published numeric stable release"})
    chosen = None
    for number, row in sorted(stable.items(), reverse=True):
        version = ".".join(map(str, number))
        names = {item["name"] for item in row["assets"]}
        if not {f"ai-agent-fabric-{version}.zip", META} <= names:
            excluded.append({"release_id": row["id"], "tag": row["tag_name"], "reason": "incomplete asset pair"})
        elif chosen is None:
            chosen = row
    require(chosen is not None, f"No complete official stable release; excluded: {excluded}")
    version = chosen["tag_name"].removeprefix("v")
    return chosen, tuple(row["id"] for row in asset_pair(chosen, version)), excluded


@contextmanager
def _stage(root, project, identity, archive, receipt):
    from .project_update import _release_snapshot

    with root.child(str(identity["release_id"]), create=True) as release, \
            release.child(identity["archive_sha256"], create=True) as base:
        promoted = None
        with base.scratch(".stage-") as scratch:
            with scratch.child("source", create=True, exclusive=True) as staged:
                unpack_package(archive, staged, identity)
                _, _, digest = _release_snapshot(staged.path, staged.path, identity["version"])
                require(digest == identity["runtime_manifest_sha256"],
                        "Official runtime manifest is incompatible with this trusted updater")
                staged.verify()
                expected = staged.identity
            if not base.exists("source"):
                scratch.promote_source("source", base, "source", expected)
                promoted = expected
        with base.child("source") as staged:
            info = staged.identity
            actual = info if os.name == "nt" else (info.st_dev, info.st_ino)
            if promoted is not None:
                expected = promoted if os.name == "nt" else (promoted.st_dev, promoted.st_ino)
                require(actual == expected, "Promoted official source stage was replaced")
            result = OfficialStage(project, staged.path, receipt, actual, encoded(identity), _ISSUER, staged)
            result.verify(project, result.source)
            yield result


def official_update(target, *, command, preview, repair, digest, offline, runtime_root, api=None, external_checkout=False):
    from . import project_update as transaction
    from .environment import detect_environment
    from .project_git import _git_path, _worktree_roots

    project = checked_directory(target, owned=True)
    require(not runtime_root.is_relative_to(project), "Use a trusted updater outside the target runtime")
    require(preview or (isinstance(digest, str) and DIGEST.fullmatch(digest) and offline),
            "Apply/recovery requires the exact preview digest and maintained offline confirmation")
    protected = [project]
    worktrees = []
    if any(os.path.lexists(path / ".git") for path in (project, *project.parents)):
        environment = detect_environment()
        for option in ("--git-dir", "--git-common-dir"):
            protected.append(checked_directory(_git_path(project, environment, option)))
        worktrees = [checked_directory(path) for path in _worktree_roots(project, environment)]
        protected.extend(worktrees)
    if external_checkout:
        require(all(not runtime_root.is_relative_to(path) and not path.is_relative_to(runtime_root)
                    for path in protected),
                "Reviewed updater checkout must be separate from the target and its Git worktrees")
    else:
        protected.append(runtime_root.parent.parent)
    protected.append(runtime_root)
    if command == "recover":
        # Preserve the controlled diagnostic for local-source journals.
        transaction.official_recovery_receipt(project)
    recovery_selection = transaction.official_recovery_selection(project) if command == "recover" else None
    recovery_receipt = recovery_selection[0] if recovery_selection else None
    require_anchored_cache()
    # Use a configured reader: GitHub asset API octet-stream downloads can require authentication.
    if api is None:
        api = GitHub.configured()
    reads = UpdateReadBudget()
    reads.run(lambda: official_repository(api))
    with cache_root(protected=protected) as cache, cache.child("official", create=True) as official, \
            official.child(str(REPO_ID), create=True) as root:
        with root.locked(), root.child("receipts", create=True) as receipts, ExitStack() as staging:
            if command == "recover":
                receipt_key = transaction.official_recovery_receipt(project)
                require(receipt_key == recovery_receipt, "Official recovery receipt changed during acquisition")
            else:
                receipt_key = digest if not preview else None
            receipt = None
            if receipt_key is not None:
                require(isinstance(receipt_key, str) and DIGEST.fullmatch(receipt_key), "Invalid official selection receipt")
                name = f"{receipt_key}.json"
                if command == "recover" and not receipts.exists(name):
                    _, recovery_identity, recovery_source, _, _ = recovery_selection
                    receipt = {"project": str(project), "preview_sha256": receipt_key,
                               "identity": recovery_identity, "source": recovery_source}
                else:
                    receipt = decoded(receipts.read_record(name, MAX_ARCHIVE // 128))
                require(receipt["project"] == str(project) and receipt["preview_sha256"] == receipt_key,
                        "Official receipt belongs to a different project or preview")

            def fetch():
                if receipt is not None:
                    return verify_release(api, receipt["identity"]["release_id"]), None, None, []
                selected, assets, exclusions = latest_candidate(api)
                return verify_release(api, selected["id"]), selected["tag_name"], assets, exclusions

            # Only provider reads run in the deadline worker. Even on timeout,
            # cache/receipt/target work and lock teardown stay on this thread.
            (identity, archive), selected_tag, selected_assets, excluded = reads.run(fetch)
            if receipt is not None:
                require(identity == receipt["identity"], "Exact official release or asset identity changed")
            else:
                require(identity["tag"] == selected_tag and
                        (identity["archive_asset_id"], identity["metadata_asset_id"]) == selected_assets,
                        "Official selection changed during preview")
            stage = staging.enter_context(_stage(root, project, identity, archive, receipt_key))
            if receipt is not None:
                require(receipt["source"] is None or receipt["source"] == str(stage.source), "Official receipt stage changed")
            if recovery_selection is not None:
                _, _, _, selection_path, selection_bytes = recovery_selection
                require(selection_path.read_bytes() == selection_bytes, "Recovery selection changed during acquisition")
            kwargs = {"official_stage": stage}
            if command == "recover":
                if preview:
                    return transaction.project_recovery_preview(project, stage.source, **kwargs)
                operation = transaction.repair_project_only if repair else transaction.rollback_project_only
            elif preview:
                result = transaction.project_update_preview(project, stage.source, **kwargs)
                key = result["preview_sha256"]
                name = f"{key}.json"
                data = encoded({"project": str(project), "preview_sha256": key,
                                "source": str(stage.source), "identity": identity})
                if receipts.exists(name):
                    require(receipts.read_record(name, MAX_ARCHIVE // 128) == data, "Official receipt conflicts with this preview")
                else:
                    receipts.write_record(name, data)
                return {**result, "excluded_releases": excluded}
            else:
                operation = transaction.update_project_only
            if external_checkout:
                # These observations corroborate, but never establish, the maintenance window.
                for worktree in worktrees:
                    if worktree != project:
                        transaction._require_offline(worktree, offline)
            return operation(project, stage.source, expected_preview_sha256=digest, offline_confirmed=offline, **kwargs)
