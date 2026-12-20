"""The fixed GitHub release protocol shared by installed tooling and Publish."""
from __future__ import annotations

from contextvars import ContextVar
import hashlib
from http.client import HTTPException, IncompleteRead
import json
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import re
import shutil
import subprocess
from threading import Thread
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import UUID

REPO = "ale4ko69/ai-agent-fabric"
REPO_ID = 1413581217
SLUG = f"/repos/{REPO}"
HOST = "api.github.com"
WORKFLOW = ".github/workflows/publish.yml"
MARKERS = "fabric-publish-invocation/"
CLAIMS = "fabric-publish-commit/"
CLAIM_PROTOCOL = 4
RUN_PREFIX = "Fabric Publish "  # Only for existing lightweight markers.
META = "fabric-release.json"
MAX_ARCHIVE = 64 * 1024 * 1024
MAX_META = 32 * 1024
SHA = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"[0-9a-f]{64}")
VERSION = r"(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def decoded(data):
    def pairs(entries):
        result = {}
        for key, value in entries:
            require(key not in result, "Duplicate JSON key in release protocol")
            result[key] = value
        return result
    return json.loads(data, object_pairs_hook=pairs)


def positive(value):
    require(type(value) is int and value > 0, "Invalid GitHub numeric identity")
    return value


def invocation_id(value):
    require(isinstance(value, str) and len(value) == 36, "Invalid Publish invocation")
    uid = UUID(value)
    require(str(uid) == value and uid.version == 4, "Invalid Publish invocation")
    return value


def version_tuple(value, *, source=False):
    match = re.fullmatch(VERSION + (r"(?:\.dev(?:0|[1-9][0-9]{0,8}))?" if source else ""), value)
    require(match, "Unsupported Fabric stable/source version")
    return tuple(map(int, match.groups()))


def tag_version(tag):
    if isinstance(tag, str) and re.fullmatch("v?" + VERSION, tag):
        return version_tuple(tag.removeprefix("v"))
    return None


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GitHubError(ValueError):
    def __init__(self, status):
        self.status = status
        super().__init__(f"Official GitHub API returned HTTP {status}")


class ObservationTimeout(ValueError):
    def __init__(self):
        super().__init__("Read-only Publish observation reached its deadline")


class DispatchTimeout(ValueError):
    def __init__(self):
        super().__init__("Single Publish dispatch exchange reached its deadline")


class UpdateReadTimeout(ValueError):
    def __init__(self):
        super().__init__("Official update HTTP reads reached their deadline")


_observation = ContextVar("publish_observation", default=None)
_dispatch = ContextVar("publish_dispatch", default=None)
_update_read = ContextVar("official_update_read", default=None)


class PublishObservation:
    """One absolute budget for a sequence of read-only Publish work."""
    context = _observation
    timeout_error = ObservationTimeout

    def __init__(self, seconds=90):
        self.deadline = monotonic() + seconds

    def remaining(self):
        seconds = self.deadline - monotonic()
        if seconds <= 0:
            raise self.timeout_error()
        return seconds

    def run(self, operation):
        self.remaining()
        results = SimpleQueue()

        def exchange():
            token = self.context.set(self)
            try:
                self.remaining()
                results.put((True, operation()))
            except BaseException as error:
                results.put((False, error))
            finally:
                self.context.reset(token)

        # A socket idle timeout cannot cap DNS, headers or trickling bodies.
        # An in-flight request may unwind later without extending the caller's budget.
        Thread(target=exchange, daemon=True).start()
        try:
            ok, value = results.get(timeout=self.remaining())
        except Empty:
            raise self.timeout_error() from None
        self.remaining()
        if not ok:
            raise value
        return value


class PublishDispatch(PublishObservation):
    """Absolute budget for the one dispatch exchange, not for its observation."""
    context = _dispatch
    timeout_error = DispatchTimeout

    def __init__(self, seconds=15):
        super().__init__(seconds)


class UpdateReadBudget(PublishObservation):
    """One elapsed deadline for an update's remote reads, never its local work."""
    context = _update_read
    timeout_error = UpdateReadTimeout


class GitHub:
    """No retries, endpoint overrides, credential forwarding, or implicit proxies."""
    def __init__(self, token=None):
        self.token = token
        self.opener = build_opener(ProxyHandler({}), _NoRedirect())

    @classmethod
    def configured(cls):
        require(not any(os.environ.get(k) for k in (
            "GH_TOKEN", "GITHUB_TOKEN", "GH_HOST", "GH_CONFIG_DIR", "SSL_CERT_FILE", "SSL_CERT_DIR",
        )),
                "GitHub credential or host override is unsupported; use the configured github.com login")
        gh = shutil.which("gh")
        require(gh, "Configured GitHub CLI is unavailable")
        try:
            result = subprocess.run([gh, "auth", "token", "--hostname", "github.com"],
                                    capture_output=True, timeout=15, text=True)
        except subprocess.TimeoutExpired:
            raise ValueError("Configured github.com credential lookup timed out") from None
        token = result.stdout.strip()
        require(result.returncode == 0 and re.fullmatch(r"[A-Za-z0-9_]{10,255}", token),
                "Configured github.com credential is unavailable")
        return cls(token)

    def _request(self, url, method, body, headers, limit):
        observation = _observation.get()
        if observation is not None:
            require(method == "GET", "Publish observation permits only read-only GitHub requests")
        update = _update_read.get()
        if update is not None:
            require(method == "GET", "Official update permits only read-only GitHub requests")
        dispatch = _dispatch.get()
        if dispatch is not None:
            require(method == "POST" and re.fullmatch(
                f"https://{re.escape(HOST)}{SLUG}/actions/workflows/[1-9][0-9]*/dispatches", url),
                "Publish dispatch permits only the exact workflow dispatch request")
        budget = observation or dispatch or update
        timeout = 15 if budget is None else min(15, budget.remaining())
        incomplete = ("Incomplete Publish dispatch response" if dispatch is not None else
                      "Incomplete Publish observation response" if observation is not None else
                      "Incomplete official GitHub response; operation is unconfirmed")
        try:
            with self.opener.open(Request(url, data=body, headers=headers, method=method), timeout=timeout) as response:
                # Capture the declared length before reading; the response tracks remaining bytes.
                expected = response.length
                if budget is None:
                    data = response.read(limit + 1)
                else:
                    data = bytearray()
                    while len(data) <= limit:
                        budget.remaining()
                        chunk = response.read1(min(64 * 1024, limit + 1 - len(data)))
                        budget.remaining()
                        if not chunk:
                            break
                        data.extend(chunk)
                    data = bytes(data)
                require(len(data) <= limit, "Official GitHub response exceeded its size bound")
                require(expected is None or len(data) == expected, incomplete)
                return response.status, data
        except HTTPError as error:
            with error:
                if budget is not None:
                    budget.remaining()
                if error.code in (302, 307):
                    return error.code, error.headers.get("Location", "")
                raise GitHubError(error.code) from None
        except IncompleteRead:
            if budget is not None:
                budget.remaining()
            raise ValueError(incomplete) from None
        except (OSError, HTTPException):
            if budget is not None:
                budget.remaining()
            else:
                raise ValueError("Official GitHub transport or protocol failed; operation is unconfirmed") from None
            if observation is not None:
                raise ValueError("Official GitHub observation transport failed") from None
            if update is not None:
                raise ValueError("Official update HTTP transport or protocol failed") from None
            raise ValueError("Official GitHub transport failed; write outcome may be unknown") from None

    def request(self, path, *, method="GET", payload=None, status=200):
        require(path == "/user" or path.startswith(SLUG + "/") or path == SLUG, "Invalid official API route")
        headers = self._headers("application/vnd.github+json")
        if payload is not None:
            headers["Content-Type"] = "application/json"
        code, data = self._request(f"https://{HOST}{path}", method,
                                   None if payload is None else encoded(payload), headers, 8 * 1024 * 1024)
        require(code == status, f"Unexpected official GitHub response HTTP {code}; operation is unconfirmed")
        return decoded(data)

    def _headers(self, accept):
        return {"Accept": accept, "User-Agent": "AI-Agent-Fabric",
                "X-GitHub-Api-Version": "2022-11-28",
                **({"Authorization": f"Bearer {self.token}"} if self.token else {})}

    def pages(self, route):
        for page in range(1, 101):
            rows = self.request(f"{SLUG}/{route}?per_page=100&page={page}")
            require(isinstance(rows, list) and len(rows) <= 100, "Unexpected official inventory response")
            yield from rows
            if len(rows) < 100:
                return
        raise ValueError("Official inventory exceeded its pagination bound")

    def asset_bytes(self, asset_id, limit):
        code, data = self._request(f"https://{HOST}{SLUG}/releases/assets/{positive(asset_id)}",
                                   "GET", None, self._headers("application/octet-stream"), limit)
        if code in (302, 307):
            url = urlsplit(data)
            require(url.scheme == "https" and url.netloc in {
                "release-assets.githubusercontent.com", "objects.githubusercontent.com",
            } and not url.fragment, "Unsupported GitHub release asset redirect")
            code, data = self._request(data, "GET", None, {"User-Agent": "AI-Agent-Fabric"}, limit)
        require(code == 200, "Could not read exact official asset bytes")
        return data

    def upload(self, release_id, name, data):
        require(name == META or re.fullmatch(r"ai-agent-fabric-" + VERSION + r"\.zip", name),
                "Unsupported official asset name")
        headers = self._headers("application/vnd.github+json")
        headers["Content-Type"] = "application/json" if name == META else "application/zip"
        code, result = self._request(
            f"https://uploads.github.com{SLUG}/releases/{positive(release_id)}/assets?name={name}",
            "POST", data, headers, MAX_META)
        require(code == 201, "Official asset upload is unconfirmed")
        return decoded(result)


def official_repository(api):
    row = api.request(SLUG)
    require(row["id"] == REPO_ID and row["full_name"] == REPO and row["default_branch"] == "main"
            and row["html_url"] == f"https://github.com/{REPO}", "Official repository identity mismatch")
    return row


def main_sha(api):
    row = api.request(SLUG + "/git/ref/heads/main")
    require(row["ref"] == "refs/heads/main" and row["object"]["type"] == "commit"
            and SHA.fullmatch(row["object"]["sha"]), "Official main identity mismatch")
    return row["object"]["sha"]


def workflow_id(api):
    row = api.request(SLUG + "/actions/workflows/publish.yml")
    require(row["path"] == WORKFLOW and row["state"] == "active", "Official Publish workflow is unavailable")
    return positive(row["id"])


def tag_target(api, tag, *, absent=False):
    require(tag_version(tag) is not None or tag == MARKERS + invocation_id(tag.removeprefix(MARKERS)),
            "Invalid official tag")
    try:
        row = api.request(SLUG + "/git/ref/tags/" + tag)
    except GitHubError as error:
        if absent and error.status == 404:
            return None
        raise
    require(row["ref"] == "refs/tags/" + tag and row["object"]["type"] == "commit"
            and SHA.fullmatch(row["object"]["sha"]), "Unexpected official tag target")
    return row["object"]["sha"]


def run_identity(row, record, *, legacy=False):
    run = positive(record["run_id"])
    require(positive(row["id"]) == run and positive(row["workflow_id"]) == record["workflow_id"]
            and positive(row["repository"]["id"]) == positive(row["head_repository"]["id"]) == REPO_ID
            and row["repository"]["full_name"] == row["head_repository"]["full_name"] == REPO
            and row["event"] == "workflow_dispatch" and row["head_branch"] == "main"
            and row["path"] in (WORKFLOW, WORKFLOW + "@refs/heads/main")
            and row["head_sha"] == record["main_sha"] and positive(row["run_attempt"]) == 1
            and (not legacy or row["display_title"] == RUN_PREFIX + invocation_id(record["invocation"]))
            and positive(row["actor"]["id"]) == positive(row["triggering_actor"]["id"]) == record["actor_id"]
            and row["actor"]["login"] == row["triggering_actor"]["login"] == record["actor"]
            and row["html_url"] == f"https://github.com/{REPO}/actions/runs/{run}",
            "Returned Publish run is not attributable to this invocation and actor")


def exact_attempt(api, record, *, legacy=False):
    run = positive(record["run_id"])
    row = api.request(f"{SLUG}/actions/runs/{run}/attempts/1")
    run_identity(row, record, legacy=legacy)
    return row


def marker_message(record):
    actor = record["actor"]
    require(isinstance(actor, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,99}(?:\[bot\])?", actor),
            "Invalid Publish actor")
    commit = record["main_sha"]
    require(SHA.fullmatch(commit), "Invalid Publish marker commit")
    return encoded({"schema_version": 1, "repository": REPO, "repository_id": REPO_ID,
                    "workflow": WORKFLOW, "workflow_id": positive(record["workflow_id"]),
                    "actor": actor, "actor_id": positive(record["actor_id"]),
                    "invocation": invocation_id(record["invocation"]), "run_id": positive(record["run_id"]),
                    "attempt": 1, "commit": commit}).decode("ascii") + "\n"


def marker_ref(api, invocation, *, absent=False):
    tag = MARKERS + invocation_id(invocation)
    try:
        row = api.request(SLUG + "/git/ref/tags/" + tag)
    except GitHubError as error:
        if absent and error.status == 404:
            return None
        raise
    target = row["object"]
    require(row["ref"] == "refs/tags/" + tag and target["type"] in {"commit", "tag"}
            and SHA.fullmatch(target["sha"]), "Invalid Publish marker ref")
    return target["type"], target["sha"]


def annotated_marker(api, invocation, oid):
    require(SHA.fullmatch(oid), "Invalid Publish marker object ID")
    row = api.request(f"{SLUG}/git/tags/{oid}")
    message = row["message"]
    require(row["sha"] == oid and row["tag"] == MARKERS + invocation_id(invocation)
            and isinstance(message, str) and len(message) <= 2048,
            "Unexpected Publish annotation")
    binding = decoded(message)
    require(isinstance(binding, dict), "Invalid Publish annotation")
    record = {key: binding[key] for key in ("invocation", "workflow_id", "run_id", "actor_id", "actor")}
    record["main_sha"] = binding["commit"]
    require(record["invocation"] == invocation and message == marker_message(record)
            and row["object"]["type"] == "commit" and row["object"]["sha"] == record["main_sha"],
            "Invalid Publish annotation binding or peeled commit")
    return record


def claim_tag(commit):
    require(isinstance(commit, str) and SHA.fullmatch(commit), "Invalid Publish claim commit")
    return CLAIMS + commit


def claim_message(record, version):
    version_tuple(version)
    return encoded({**decoded(marker_message(record)), "kind": "commit-claim",
                    "version": version, "tag": version}).decode("ascii") + "\n"


def claim_ref(api, commit, *, absent=False):
    ref = "refs/tags/" + claim_tag(commit)
    try:
        row = api.request(SLUG + "/git/ref/" + ref.removeprefix("refs/"))
    except GitHubError as error:
        if absent and error.status == 404:
            return None
        raise
    target = row["object"]
    require(row["ref"] == ref and target["type"] == "tag" and SHA.fullmatch(target["sha"]),
            "Invalid Publish commit claim ref")
    return target["sha"]


def annotated_claim(api, commit, oid):
    require(SHA.fullmatch(oid), "Invalid Publish claim object ID")
    row = api.request(f"{SLUG}/git/tags/{oid}")
    message = row["message"]
    require(row["sha"] == oid and row["tag"] == claim_tag(commit)
            and isinstance(message, str) and len(message) <= 2048,
            "Unexpected Publish commit claim annotation")
    binding = decoded(message)
    record = {key: binding[key] for key in ("invocation", "workflow_id", "run_id", "actor_id", "actor")}
    record["main_sha"] = commit
    version = binding["version"]
    require(message == claim_message(record, version)
            and row["object"]["type"] == "commit" and row["object"]["sha"] == commit,
            "Invalid Publish commit claim binding or peeled commit")
    return record, version


def winning_claim(api, record, version, oid):
    require(claim_ref(api, record["main_sha"]) == oid, "Publish commit claim ref does not match its winning object")
    bound, chosen = annotated_claim(api, record["main_sha"], oid)
    require(chosen == version and all(record[k] == v for k, v in bound.items()),
            "Publish commit claim does not bind the exact winning run and version")


def alias_free(api, version):
    require(tag_target(api, "v" + version, absent=True) is None, "Conflicting official version tag alias")


def stable_rows(rows):
    seen = set()
    for row in rows:
        version = tag_version(row["tag_name"])
        if version is None or row["draft"] is not False or row["prerelease"] is not False or not row["published_at"]:
            continue
        require(version not in seen, "Conflicting numeric stable release records")
        seen.add(version)
        yield version, row


def version_for_publish(source, stable, tags):
    floor = version_tuple(source, source=True)
    require(not any(v[:2] > floor[:2] for v in stable), "Published stable line is newer than source")
    next_patch = max((v[2] + 1 for v in stable if v[:2] == floor[:2]), default=0)
    candidate = (*floor[:2], max(next_patch, floor[2]))
    require(not any(v == candidate or (v > candidate and v not in stable)
                    for v in map(tag_version, tags) if v is not None),
            "Candidate tag or higher orphan tag exists; resolve the conflict before Publish")
    version = ".".join(map(str, candidate))
    version_tuple(version)
    return version


def asset_pair(row, version):
    names = (f"ai-agent-fabric-{version}.zip", META)
    groups = [[a for a in row["assets"] if a["name"] == name] for name in names]
    if not all(groups):
        return None
    require(all(len(group) == 1 for group in groups), "Conflicting official release asset names")
    return tuple(group[0] for group in groups)


def managed_body(invocation, run, attempt):
    return f"Fabric Publish invocation `{invocation}`, run `{run}`, attempt `{attempt}`."


def verify_release(api, release_id, *, draft=False, admitted=None, dispatch=None):
    """Read exact release and assets by ID. A matching name alone proves nothing."""
    require((not draft or admitted is not None) and (admitted is None or dispatch is None),
            "Draft verification requires the exact admitted job")
    row = api.request(f"{SLUG}/releases/{positive(release_id)}")
    version = row["tag_name"]
    version_tuple(version)
    require(row["id"] == release_id and row["draft"] is draft and row["prerelease"] is False
            and (draft or bool(row["published_at"])) and row["name"] == f"AI Agent Fabric {version}"
            and (draft or row["html_url"] == f"https://github.com/{REPO}/releases/tag/{version}"),
            "Official release identity or visibility mismatch")
    pair = asset_pair(row, version)
    require(pair and len(row["assets"]) == 2 and pair[0]["id"] != pair[1]["id"],
            "Official release asset inventory mismatch")
    for asset, limit in zip(pair, (MAX_ARCHIVE, MAX_META)):
        actual = api.request(f"{SLUG}/releases/assets/{positive(asset['id'])}")
        require(all(actual[key] == asset[key] for key in ("id", "name", "size", "state", "digest"))
                and actual["state"] == "uploaded" and positive(asset["size"]) <= limit
                and re.fullmatch("sha256:" + DIGEST.pattern, asset["digest"]),
                "Official asset identity, state, size or digest mismatch")
    meta_bytes = api.asset_bytes(pair[1]["id"], MAX_META)
    require(len(meta_bytes) == pair[1]["size"] and "sha256:" + sha256(meta_bytes) == pair[1]["digest"],
            "Official metadata asset bytes mismatch")
    meta = decoded(meta_bytes)
    schema = meta["schema_version"]
    require(type(schema) is int and schema in (1, 2, 3, CLAIM_PROTOCOL), "Unsupported release metadata schema")
    has_claim = schema in (3, CLAIM_PROTOCOL)
    extras = {"marker_sha"} if schema in (2, 3) else set()
    if has_claim:
        extras |= {"claim_ref", "claim_sha"}
    require(set(meta) == ({"schema_version", "repository", "repository_id", "version", "tag", "commit",
                          "workflow_id", "invocation", "run_id", "attempt", "archive_size", "archive_sha256",
                          "source_sha256", "runtime_manifest_sha256"} | extras),
            "Unknown official metadata contract")
    invocation = invocation_id(meta["invocation"])
    positive(meta["workflow_id"])
    positive(meta["run_id"])
    require(meta["repository"] == REPO and meta["repository_id"] == REPO_ID
            and meta["version"] == meta["tag"] == version and positive(meta["attempt"]) == 1
            and SHA.fullmatch(meta["commit"]) and row["target_commitish"] == meta["commit"]
            and row["body"] == managed_body(invocation, meta["run_id"], 1)
            and meta["archive_size"] == pair[0]["size"]
            and "sha256:" + meta["archive_sha256"] == pair[0]["digest"]
            and all(DIGEST.fullmatch(meta[key]) for key in ("source_sha256", "runtime_manifest_sha256")),
            "Official release metadata does not match its release and assets")
    require(tag_target(api, version) == meta["commit"], "Official version ref changed")
    marker = marker_ref(api, invocation) if schema != CLAIM_PROTOCOL else None
    record = {"invocation": invocation, "workflow_id": meta["workflow_id"],
              "run_id": meta["run_id"], "main_sha": meta["commit"]}
    require(record["workflow_id"] == workflow_id(api), "Release is not from the registered Publish workflow")
    if schema == 1:
        require(admitted is None and marker == ("commit", meta["commit"]),
                "Legacy release requires its exact lightweight marker")
    elif marker is not None:
        require(marker == ("tag", meta["marker_sha"]), "Release requires its exact annotated winning marker")
        bound = annotated_marker(api, invocation, meta["marker_sha"])
        require(all(bound[k] == v for k, v in record.items()), "Release does not match the winning marker")
        record = bound
    if has_claim:
        require(meta["claim_ref"] == "refs/tags/" + claim_tag(meta["commit"]),
                "Unexpected release commit claim ref")
        require(claim_ref(api, meta["commit"]) == meta["claim_sha"], "Release commit claim ref mismatch")
        bound, chosen = annotated_claim(api, meta["commit"], meta["claim_sha"])
        require(chosen == version and all(bound[k] == v for k, v in record.items()),
                "Release does not match the winning commit claim")
        record = bound
    else:
        require(admitted is None and claim_ref(api, meta["commit"], absent=True) is None,
                "Legacy release cannot use claim-era admission or coexist with a commit claim")
    if admitted is not None or dispatch is not None:
        expected = admitted if admitted is not None else dispatch
        require(expected.get("protocol", CLAIM_PROTOCOL) == schema and all(expected[k] == v for k, v in record.items()),
                "Release does not match the exact admitted job or dispatch receipt")
    if admitted is None:
        if schema == 1:
            if dispatch is None:
                attempt = api.request(f"{SLUG}/actions/runs/{record['run_id']}/attempts/1")
                record.update(actor=attempt["actor"]["login"], actor_id=positive(attempt["actor"]["id"]))
                run_identity(attempt, record, legacy=True)
            else:
                attempt = exact_attempt(api, dispatch, legacy=True)
        else:
            attempt = exact_attempt(api, record)
        require(attempt["status"] == "completed" and attempt["conclusion"] == "success",
                f"Winning run {record['run_id']} attempt 1 did not complete successfully")
    payload = api.asset_bytes(pair[0]["id"], MAX_ARCHIVE)
    require(len(payload) == meta["archive_size"] and sha256(payload) == meta["archive_sha256"],
            "Official archive bytes mismatch")
    require(tag_target(api, version) == meta["commit"], "Official version ref changed during readback")
    if marker is not None:
        require(marker_ref(api, invocation) == marker, "Official invocation ref changed during readback")
    if has_claim:
        winning_claim(api, record, version, meta["claim_sha"])
    else:
        require(claim_ref(api, meta["commit"], absent=True) is None, "Commit claim appeared during legacy readback")
    alias_free(api, version)
    identity = {**meta, "release_id": release_id, "archive_asset_id": pair[0]["id"],
                "metadata_asset_id": pair[1]["id"], "metadata_sha256": sha256(meta_bytes)}
    return identity, payload
