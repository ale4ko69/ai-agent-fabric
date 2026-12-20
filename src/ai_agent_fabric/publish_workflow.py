"""The official workflow's exact-commit producer; not an installed CLI route."""
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import re
import subprocess
import tempfile
import zipfile

from . import distribution
from .official_release import (
    CLAIM_PROTOCOL, MARKERS, MAX_ARCHIVE, META, REPO, REPO_ID, SHA, SLUG, WORKFLOW, GitHub, alias_free,
    annotated_claim, claim_message, claim_ref, claim_tag, encoded, exact_attempt, invocation_id, main_sha,
    managed_body, official_repository, positive, require, sha256, stable_rows,
    tag_target, tag_version, verify_release, version_for_publish, winning_claim, workflow_id,
)
from .official_stage import MAX_EXPANDED, MAX_FILES, PRODUCER_RUNTIME, archive_source, source_inventory, unpack_package
from .project_install import RUNTIME_DIRECTORY
from .project_update import _release_snapshot


def _git(*args):
    env = {key: value for key, value in os.environ.items() if key != "PUBLISH_TOKEN"}
    result = subprocess.run(["git", *args], env=env, capture_output=True, timeout=60)
    require(result.returncode == 0, "Could not materialize the exact tracked Publish source")
    return result.stdout


def tracked_source(sha, destination):
    require(_git("rev-parse", "HEAD").decode().strip() == sha, "Workflow checkout drifted")
    assets = distribution.RELEASE_ASSETS
    tree = _git("ls-tree", "-lrz", sha, "--", *assets)
    expected = {}
    total = 0
    for entry in tree.rstrip(b"\0").split(b"\0"):
        identity, path = entry.split(b"\t", 1)
        mode, kind, oid, size = identity.decode("ascii").split()
        require(mode in {"100644", "100755"} and kind == "blob" and SHA.fullmatch(oid),
                "Declared source contains a Git link or nonregular entry")
        total += int(size)
        require(int(size) <= MAX_ARCHIVE and total <= MAX_EXPANDED and len(expected) < MAX_FILES,
                "Tracked source exceeds Publish bundle bounds")
        expected[path.decode("utf-8")] = oid
    archive = _git("archive", "--format=zip", sha, "--", *assets)
    require(archive_source(archive, destination) == set(expected) == source_inventory(destination),
            "Tracked source and declared source inventory differ")
    for name, oid in expected.items():
        data = (destination / name).read_bytes()
        require(hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest() == oid,
                "Tracked source bytes changed in materialization")


def _project_version(source, version=None):
    import tomllib  # Workflow Python is at least 3.11; installed consumer never uses this.

    file = source / "pyproject.toml"
    text = file.read_text(encoding="utf-8")
    current = tomllib.loads(text)["project"]["version"]
    if version is None:
        return current
    section = re.search(r"(?m)^\[project\][ \t]*\n((?:[^\n]*\n)*?)(?=^\[|\Z)", text)
    require(section, "Unsupported project version declaration")
    replaced, count = re.subn(r'(?m)^version[ \t]*=[ \t]*"[^"\n]+"[ \t]*$',
                              f'version = "{version}"', section[1])
    require(count == 1, "Unsupported project version declaration")
    result = text[:section.start(1)] + replaced + text[section.end(1):]
    require(tomllib.loads(result)["project"]["version"] == version, "Could not normalize project version")
    file.write_text(result, encoding="utf-8")


def build(source, scratch, version, record):
    _project_version(source, version)
    files, _, manifest = _release_snapshot(source, source, version)
    # Verify the normal exact installed runtime file set in workflow-private staging only.
    private_home = scratch / "verify-runtime"
    for relative, data in files.items():
        output = private_home / relative.removeprefix(".agent-fabric/runtime/")
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(data)
    (private_home / "installation.json").write_bytes(encoded(
        {"schema_version": 1, "fabric_home": str(private_home), "current_release": version,
         "releases": [{"version": version, "path": f"releases/{version}", "manifest_sha256": manifest}]}))
    distribution._validate_installed_release(private_home, version)

    path = scratch / "source.zip"
    with zipfile.ZipFile(path, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for name in sorted(source_inventory(source)):
            archive.write(source / name, name)
        prefix = f"{RUNTIME_DIRECTORY}/releases/{version}/"
        for name, data in sorted(files.items()):
            if name.startswith(prefix):
                archive.writestr(PRODUCER_RUNTIME + name.removeprefix(prefix), data)
    require(path.stat().st_size <= MAX_ARCHIVE, "Official bundle is too large")
    payload = path.read_bytes()
    meta = {
        "schema_version": CLAIM_PROTOCOL, "repository": REPO, "repository_id": REPO_ID, "version": version,
        "tag": version, "commit": record["main_sha"], "workflow_id": record["workflow_id"],
        "invocation": record["invocation"], "run_id": record["run_id"], "attempt": 1,
        "archive_size": len(payload), "archive_sha256": sha256(payload),
        "source_sha256": distribution.release_source_digest(source), "runtime_manifest_sha256": manifest,
    }
    verified = scratch / "verify-source"
    verified.mkdir()
    verify_package(payload, meta, verified)
    return meta, payload


def verify_package(archive, identity, destination):
    unpack_package(archive, destination, identity)


def inventory(api, *, target, verify_archive, observations, dispatch=None):
    releases = list(api.pages("releases"))
    stable = dict(stable_rows(releases))
    tags = [r["name"] for r in api.pages("tags")]
    require(len(tags) == len(set(tags)), "Conflicting tag inventory")
    numeric_tags = [tag for tag in tags if tag_version(tag) is not None]
    require(len(numeric_tags) <= 512, "Numeric tag verification exceeds its inventory bound")
    target_tags = {tag for tag in numeric_tags if _peeled_ref(api, tag) == target}
    matches = [row for row in releases if row.get("target_commitish") == target or row["tag_name"] in target_tags]
    if matches:
        observations["observed_release_ids"] = [positive(row["id"]) for row in matches]
    require(len(matches) <= 1, "Multiple publications for the exact official main commit")
    for row in releases:
        if tag_version(row["tag_name"]) is not None:
            require(row["draft"] is False, f"Unresolved numeric draft release {row['id']}")
            require(row["tag_name"] in tags, f"Numeric release {row['id']} has no corroborated version ref")
    match = None
    allowed_markers = set()
    if matches:
        match, archive = verify_release(api, positive(matches[0]["id"]), dispatch=dispatch)
        observations.update(observed_run_id=match["run_id"], observed_invocation=match["invocation"],
                            observed_attempt=match["attempt"])
        require(match["commit"] == target and target_tags == {match["tag"]},
                "Unattributable or conflicting numeric ref for the exact official main commit")
        if match["schema_version"] != CLAIM_PROTOCOL:
            allowed_markers.add(MARKERS + match["invocation"])
        verify_archive(archive, match)
    else:
        require(not target_tags, "Unattributable numeric ref for the exact official main commit")
    markers = [tag for tag in tags if tag.startswith(MARKERS)]
    require(len(markers) <= 256, "Visible invocation ref verification exceeds its inventory bound")
    for tag in markers:
        invocation_id(tag.removeprefix(MARKERS))
        require(_peeled_ref(api, tag) != target or tag in allowed_markers,
                f"Unresolved invocation ref {tag} for the exact official main commit")
    return stable, tags, match


def _peeled_ref(api, tag):
    row = api.request(SLUG + "/git/ref/tags/" + tag)
    require(row["ref"] == "refs/tags/" + tag, "Publish inventory ref mismatch")
    target = row["object"]
    for _ in range(4):
        oid = target["sha"]
        require(SHA.fullmatch(oid), "Invalid Publish ref object ID")
        if target["type"] == "commit":
            return oid
        require(target["type"] == "tag", "Unsupported Publish ref target")
        row = api.request(f"{SLUG}/git/tags/{oid}")
        require(row["sha"] == oid, "Publish tag object identity mismatch")
        target = row["object"]
    raise ValueError("Publish ref peel exceeded its bound")


def commit_evidence(api, sha, verify_archive, *, dispatch=None):
    """Repository observation only: never a caller's dispatch receipt."""
    oid = claim_ref(api, sha, absent=True)
    details = {}
    if oid:
        details.update(claim_ref="refs/tags/" + claim_tag(sha), claim_sha=oid)
    try:
        if oid:
            bound, version = annotated_claim(api, sha, oid)
            details.update(claim_invocation=bound["invocation"], claim_run_id=bound["run_id"],
                           claim_attempt=1, claim_version=version)
        stable, tags, release = inventory(api, target=sha, verify_archive=verify_archive, observations=details,
                                          dispatch=dispatch)
        require(claim_ref(api, sha, absent=True) == oid, "Commit claim changed during observation")
        if release:
            return stable, tags, {**details, "status": "pre-existing", "release": release,
                                   "version": release["version"], "release_id": release["release_id"],
                                   "release_url": f"https://github.com/{REPO}/releases/tag/{release['tag']}"}
        if oid:
            return stable, tags, {**details, "status": "unresolved",
                                   "reason": "Commit claim has no unique verified public release"}
        return stable, tags, None
    except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile) as error:
        return None, None, {**details, "status": "unresolved", "reason": str(error)}


def _create_ref(api, tag, sha):
    row = api.request(SLUG + "/git/refs", method="POST", status=201,
                      payload={"ref": "refs/tags/" + tag, "sha": sha})
    require(row["ref"] == "refs/tags/" + tag and row["object"]["type"] == "commit"
            and row["object"]["sha"] == sha and tag_target(api, tag) == sha,
            "Create-only Publish ref is unconfirmed; inspect partial state")


def _create_annotation(api, name, message, sha):
    tag = api.request(SLUG + "/git/tags", method="POST", status=201,
                      payload={"tag": name, "message": message, "object": sha, "type": "commit",
                               "tagger": {"name": "AI Agent Fabric Publish",
                                          "email": "41898282+github-actions[bot]@users.noreply.github.com",
                                          "date": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}})
    oid = tag["sha"]
    require(SHA.fullmatch(oid) and tag["tag"] == name and tag["message"] == message
            and tag["object"]["type"] == "commit" and tag["object"]["sha"] == sha,
            "Publish annotated object creation is unconfirmed")
    return oid


def _create_annotated_ref(api, name, oid):
    ref = "refs/tags/" + name
    receipt = api.request(SLUG + "/git/refs", method="POST", status=201, payload={"ref": ref, "sha": oid})
    require(receipt["ref"] == ref and receipt["object"]["type"] == "tag" and receipt["object"]["sha"] == oid,
            "Create-only Publish annotated ref receipt is unconfirmed")


def produce(api, record, meta, archive):
    invocation, sha, version = record["invocation"], record["main_sha"], meta["version"]

    def current():
        require(main_sha(api) == sha, "Default main changed; do not publish a different commit")

    def refs():
        alias_free(api, version)
        winning_claim(api, record, version, claim_oid)
        require(tag_target(api, version) == sha, "Publish ref changed before release promotion")

    current()
    require(claim_ref(api, sha, absent=True) is None, "Publish commit was already claimed")
    name = claim_tag(sha)
    print(f"Attempting commit claim refs/tags/{name}, version {version}", flush=True)
    claim_oid = _create_annotation(api, name, claim_message(record, version), sha)
    current()
    _create_annotated_ref(api, name, claim_oid)
    winning_claim(api, record, version, claim_oid)
    print(f"Winning commit claim refs/tags/{name}, object {claim_oid}, version {version}", flush=True)
    current()
    meta = {**meta, "claim_ref": "refs/tags/" + name, "claim_sha": claim_oid}
    alias_free(api, version)
    _create_ref(api, version, sha)
    current()
    refs()
    body = managed_body(invocation, record["run_id"], 1)
    row = api.request(SLUG + "/releases", method="POST", status=201,
                      payload={"tag_name": version, "target_commitish": sha, "name": f"AI Agent Fabric {version}",
                               "body": body, "draft": True, "prerelease": False})
    release_id = positive(row["id"])
    print(f"Draft release ID {release_id}", flush=True)
    require(row["tag_name"] == version and row["target_commitish"] == sha and row["draft"] is True
            and row["prerelease"] is False and row["body"] == body and row["assets"] == [],
            "Created draft receipt is not attributable")
    uploaded = []
    for name, data in ((f"ai-agent-fabric-{version}.zip", archive), (META, encoded(meta))):
        current()
        refs()
        asset = api.upload(release_id, name, data)
        uploaded.append(positive(asset["id"]))
        require(asset["name"] == name and asset["state"] == "uploaded"
                and asset["size"] == len(data) and asset["digest"] == "sha256:" + sha256(data),
                "Upload receipt is not attributable")
    identity, observed = verify_release(api, release_id, draft=True, admitted=record)
    require(all(identity[k] == v for k, v in meta.items()) and observed == archive
            and uploaded == [identity["archive_asset_id"], identity["metadata_asset_id"]],
            "Readback of draft or assets differs from this workflow's writes")
    current()
    refs()
    result = api.request(f"{SLUG}/releases/{release_id}", method="PATCH", payload={"draft": False})
    require(result["id"] == release_id and result["draft"] is False, "Release promotion is unconfirmed")
    public, observed = verify_release(api, release_id, admitted=record)
    require(public == identity and observed == archive, "Promoted release changed")
    print(f"Verified {version}: https://github.com/{REPO}/releases/tag/{version}", flush=True)


def admit(api, env):
    invocation = invocation_id(env["PUBLISH_INVOCATION"])
    sha = env["PUBLISH_EXPECTED_MAIN_SHA"]
    require(SHA.fullmatch(sha) and env["GITHUB_SHA"] == sha
            and env["GITHUB_REPOSITORY"] == REPO and env["GITHUB_REPOSITORY_ID"] == str(REPO_ID)
            and env["GITHUB_SERVER_URL"] == "https://github.com" and env["GITHUB_API_URL"] == "https://api.github.com"
            and env["GITHUB_REF"] == "refs/heads/main" and env["GITHUB_EVENT_NAME"] == "workflow_dispatch"
            and env["GITHUB_WORKFLOW_REF"] == f"{REPO}/{WORKFLOW}@refs/heads/main"
            and env["GITHUB_WORKFLOW_SHA"] == sha and env["GITHUB_RUN_ATTEMPT"] == "1",
            "Unsupported Publish workflow identity, ref, revision or rerun")
    official_repository(api)
    require(main_sha(api) == sha, "Default main changed before admission")
    record = {"invocation": invocation, "main_sha": sha, "workflow_id": workflow_id(api),
              "run_id": positive(int(env["GITHUB_RUN_ID"])), "actor_id": positive(int(env["GITHUB_ACTOR_ID"])),
              "actor": env["GITHUB_ACTOR"]}
    require(exact_attempt(api, record)["status"] == "in_progress",
            "Only the running original official attempt may publish")
    return record


def main():
    try:
        api = GitHub(os.environ["PUBLISH_TOKEN"])
        record = admit(api, os.environ)
        print(f"Invocation {record['invocation']}, run ID {record['run_id']}, attempt 1", flush=True)

        def verify_existing(archive, identity):
            with tempfile.TemporaryDirectory(dir=os.environ["RUNNER_TEMP"], prefix="fabric-verify-") as scratch:
                verify_package(archive, identity, Path(scratch))

        stable, tags, prior = commit_evidence(api, record["main_sha"], verify_existing)
        require(prior is None, f"Read-only prior commit evidence: {prior}")
        with tempfile.TemporaryDirectory(dir=os.environ["RUNNER_TEMP"], prefix="fabric-publish-") as scratch:
            root = Path(scratch)
            source = root / "source"
            source.mkdir()
            tracked_source(record["main_sha"], source)
            version = version_for_publish(_project_version(source), stable, tags)
            require(tag_target(api, version, absent=True) is None, "Publish version ref is already occupied")
            alias_free(api, version)
            meta, archive = build(source, root, version, record)
            produce(api, record, meta, archive)
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as error:
        raise SystemExit(f"Publish stopped; any partial state requires separate inspection: {error}") from None


if __name__ == "__main__":
    main()
