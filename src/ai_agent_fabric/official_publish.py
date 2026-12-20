"""Explicit one-send installed Publish command and exact-result reconciliation."""
import os
from pathlib import Path
import shutil
import subprocess
import time
from uuid import uuid4

from . import distribution
from .official_cache import verification_scratch
from .official_release import (
    CLAIM_PROTOCOL, HOST, REPO, SLUG, SHA, GitHub, ObservationTimeout, PublishDispatch, PublishObservation,
    decoded, exact_attempt, invocation_id, main_sha, marker_message,
    official_repository, positive, require, workflow_id,
)
from .project_install import checked_directory


def installed_runtime(module_file):
    root = Path(module_file).resolve().parents[2]
    require(root.parent.name == "releases" and root == checked_directory(root, owned=True),
            "Use the installed ai-agent-fabric dispatcher; the source bootstrap is not an official route")
    distribution._validate_installed_release(root.parent.parent, root.name)
    return root


def _checkout(cwd, project_runtime):
    cwd = checked_directory(cwd, owned=True)
    git = shutil.which("git")
    require(git, "Git is required to verify the official source checkout")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_NO_REPLACE_OBJECTS"] = "1"

    def read(*args):
        try:
            result = subprocess.run([git, "-C", str(cwd), *args], env=env,
                                    capture_output=True, timeout=15, text=True)
        except subprocess.TimeoutExpired:
            raise ValueError("Official source checkout verification timed out") from None
        require(result.returncode == 0, "Could not verify the official source checkout")
        return result.stdout.strip()

    root = checked_directory(read("rev-parse", "--show-toplevel"), owned=True)
    require(root == cwd and (project_runtime is None or project_runtime == root),
            "Run Publish at the root of its official bound checkout")
    allowed = {f"https://github.com/{REPO}", f"https://github.com/{REPO}.git",
               f"git@github.com:{REPO}.git", f"ssh://git@github.com/{REPO}.git"}
    require(read("remote", "get-url", "--all", "origin") in allowed
            and read("remote", "get-url", "--push", "--all", "origin") in allowed,
            "Official source origin does not match github.com")
    require(SHA.fullmatch(read("rev-parse", "HEAD")), "Official checkout HEAD is unavailable")
    if project_runtime is not None:
        distribution.require_bound_project(root, root / ".agent-fabric/runtime")

    def confirm_main(expected):
        require(read("rev-parse", "--verify", "refs/remotes/origin/main^{commit}") == expected,
                "Official origin/main tracking ref does not match current GitHub main; verify it before a fresh Publish")
        require(read("rev-parse", "--verify", "HEAD^{commit}") == expected,
                "Publish requires the official main commit checked out at HEAD")

    return root, confirm_main


class _ArchiveProof:
    """Pass bytes from the bounded provider worker to caller-owned scratch work."""
    package = None

    def capture(self, archive, identity):
        self.package = (archive, identity)

    def verify(self, observation, verifier):
        observation.remaining()
        require(self.package is not None, "Verified publication lacks archive proof")
        verifier(*self.package)
        observation.remaining()

    def repository_result(self, result, observation, verifier):
        if result is not None and result["status"] == "pre-existing":
            try:
                self.verify(observation, verifier)
            except (OSError, ValueError, KeyError, TypeError) as error:
                return {**{key: value for key, value in result.items()
                           if key not in {"release", "version", "release_id", "release_url"}},
                        "status": "unresolved", "reason": str(error)}
        return result


def reconcile(api, record, verify_archive, *, polls=15, sleep=time.sleep, observation=None):
    invocation = record["invocation"]
    result = {"status": "unresolved", "invocation": invocation, "main_sha": record["main_sha"],
              "workflow_id": record["workflow_id"], "actor_id": record["actor_id"], "actor": record["actor"]}

    if record.get("run_id") is None:
        return {**result, "reason": "No exact dispatch run receipt; no resend or guessed run"}
    run = positive(record["run_id"])
    result.update(run_id=run, attempt=1, run_url=f"https://github.com/{REPO}/actions/runs/{run}")
    if observation is None:
        observation = PublishObservation()
    proof = _ArchiveProof()

    def observe():
        for index in range(polls):
            observation.remaining()
            attempt = exact_attempt(api, record)
            observation.remaining()
            if attempt["status"] == "completed":
                result.update(run_status=attempt["status"], conclusion=attempt["conclusion"])
                break
            result["run_status"] = attempt["status"]
            if index + 1 < polls:
                sleep(min(4, observation.remaining()))
        else:
            raise ValueError("Exact Publish run observation reached its bound")
        observation.remaining()
        body = f"Fabric Publish invocation `{invocation}`,"
        matches = [r for r in api.pages("releases") if (r.get("body") or "").startswith(body)]
        observation.remaining()
        result["observed_release_ids"] = [positive(r["id"]) for r in matches]
        require(result["conclusion"] == "success", "Run did not succeed; any partial publication is unresolved")
        require(len(matches) == 1, "Successful run lacks a unique attributable release")
        prior = _observe_repository(api, record["main_sha"], proof.capture, dispatch=record)
        require(prior and prior["status"] == "pre-existing",
                (prior or {}).get("reason", "Successful run lacks a verified repository outcome"))
        identity = prior["release"]
        require(identity["invocation"] == invocation and identity["run_id"] == run
                and identity["workflow_id"] == record["workflow_id"]
                and identity["commit"] == record["main_sha"]
                and identity["release_id"] == result["observed_release_ids"][0],
                "Release does not match the dispatch receipt")
        return {**result, "status": "published", "version": identity["version"],
                "release_id": identity["release_id"],
                "release_url": f"https://github.com/{REPO}/releases/tag/{identity['version']}", "release": identity}

    try:
        verified = observation.run(observe)
        proof.verify(observation, verify_archive)
        return verified
    except (OSError, ValueError, KeyError, TypeError) as error:
        return {**result, "reason": str(error)}


def receipt_run(response):
    run = positive(response["workflow_run_id"])
    require(response["run_url"] == f"https://{HOST}{SLUG}/actions/runs/{run}" and
            response["html_url"] == f"https://github.com/{REPO}/actions/runs/{run}",
            "Invalid Publish dispatch receipt URLs")
    return run


def dispatch_once(api, record):
    return PublishDispatch().run(lambda: api.request(
        f"{SLUG}/actions/workflows/{record['workflow_id']}/dispatches", method="POST", status=200,
        payload={"ref": "main", "return_run_details": True,
                 "inputs": {"invocation": record["invocation"], "expected_main_sha": record["main_sha"]}}))


def _prior_output(path):
    with path.open("rb") as file:
        raw = file.read(65537)
    require(len(raw) <= 65536, "Prior Publish output exceeds its bound")
    row = decoded(raw)
    # Recognize the old flat marker only when no modern status is supplied.
    if "status" in row:
        unresolved = row["status"] in ("unresolved", "possibly-sent")
    else:
        unresolved = row.get("state") == "possibly-sent"
    require(unresolved and SHA.fullmatch(row["main_sha"]), "Prior output must describe an unresolved Publish")
    invocation_id(row["invocation"])
    # A supplied file is negative evidence only. Do not trust its run ID or
    # infer an exact caller receipt from independently observed provider state.
    return {"invocation": row["invocation"], "main_sha": row["main_sha"]}


def _observe_repository(api, expected, verify_archive, *, dispatch=None):
    from .publish_workflow import commit_evidence

    try:
        _, _, prior = commit_evidence(api, expected, verify_archive, dispatch=dispatch)
        return None if prior is None else {"main_sha": expected, **prior}
    except (OSError, ValueError, KeyError, TypeError) as error:
        return {"main_sha": expected, "status": "unresolved", "reason": str(error)}


def publish(cwd, project_runtime, runtime_root, *, reconcile_only=False, prior_outcome=None, emit=lambda _: None):
    from .publish_workflow import verify_package

    project, confirm_main = _checkout(cwd, project_runtime)
    retained = _prior_output(prior_outcome) if prior_outcome is not None else None
    scope = {"status": "unresolved", "dispatch": "not-sent"}
    if retained is not None:
        scope.update(retained)
    preflight = PublishObservation()
    proof = _ArchiveProof()

    def verify_archive(archive, identity):
        with verification_scratch(protected=(project, runtime_root, runtime_root.parent.parent)) as scratch:
            verify_package(archive, identity, scratch)

    def observe_setup():
        api = GitHub.configured()
        official_repository(api)
        workflow = workflow_id(api)
        user = api.request("/user")
        actor_id, actor = positive(user["id"]), user["login"]
        if retained is not None:
            return None, {**retained, "status": "unresolved",
                          "reason": "Retained possibly-sent output; no trusted caller receipt adopted",
                          "repository_observation": _observe_repository(api, retained["main_sha"], proof.capture)}
        scope.update(workflow_id=workflow, actor_id=actor_id, actor=actor)
        expected = main_sha(api)
        scope["main_sha"] = expected
        prior = _observe_repository(api, expected, proof.capture)
        if prior is not None:
            return None, prior
        if reconcile_only:
            return None, {"status": "unresolved", "main_sha": expected,
                          "reason": "No exact repository evidence or retained caller receipt; no dispatch requested"}
        try:
            preflight.remaining()
            confirm_main(expected)
            require(main_sha(api) == expected and workflow_id(api) == workflow,
                    "Official main or workflow changed before dispatch")
        except (OSError, ValueError, KeyError, TypeError) as error:
            return None, {**scope, "reason": str(error)}
        return api, {"invocation": str(uuid4()), "main_sha": expected, "workflow_id": workflow,
                     "actor_id": actor_id, "actor": actor, "protocol": CLAIM_PROTOCOL}

    try:
        api, record = preflight.run(observe_setup)
    except ObservationTimeout as error:
        return {**scope, "reason": str(error)}
    except (OSError, ValueError, KeyError, TypeError) as error:
        if retained is None:
            raise
        return {**scope, "reason": str(error)}
    if api is None:
        if retained is not None:
            return {**record, "repository_observation": proof.repository_result(
                record["repository_observation"], preflight, verify_archive)}
        return proof.repository_result(record, preflight, verify_archive)

    def repository_observation(observation):
        proof = _ArchiveProof()
        try:
            observed = observation.run(lambda: _observe_repository(api, record["main_sha"], proof.capture))
            return proof.repository_result(observed, observation, verify_archive)
        except ObservationTimeout as error:
            return {"main_sha": record["main_sha"], "status": "unresolved", "reason": str(error)}

    marker_message({**record, "run_id": 1})
    emit({**record, "status": "possibly-sent"})
    try:
        receipt = dispatch_once(api, record)
        run = receipt_run(receipt)
    except (OSError, ValueError, KeyError, TypeError) as error:
        return {**record, "status": "unresolved", "reason": f"No exact dispatch run receipt; no resend: {error}",
                "repository_observation": repository_observation(PublishObservation())}
    emit({**record, "status": "unresolved", "run_id": run, "attempt": 1, "dispatch_receipt": receipt})
    observation = PublishObservation()
    result = reconcile(api, {**record, "run_id": run}, verify_archive, observation=observation)
    if result["status"] == "unresolved":
        result["repository_observation"] = repository_observation(observation)
    return result
