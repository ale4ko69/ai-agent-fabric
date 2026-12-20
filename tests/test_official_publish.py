"""The release producer and installed command, with no provider or launcher calls."""
from contextlib import contextmanager, nullcontext
from http.client import HTTPException, IncompleteRead
from io import BytesIO
import os
from pathlib import Path
import tempfile
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

from ai_agent_fabric import official_cache, official_publish as publish, official_release as protocol
from ai_agent_fabric import publish_workflow as workflow


COMMIT = "1" * 40
INVOCATION = "b0a2d165-51c9-482e-83aa-41e620c58bb6"
ARCHIVE = b"fake archive (full staged-source check is exercised independently)"
VERSION = "0.1.40"
REPO = {"id": protocol.REPO_ID, "full_name": protocol.REPO,
        "default_branch": "main", "html_url": f"https://github.com/{protocol.REPO}"}


@contextmanager
def private_fixture(path):
    if os.name == "nt":
        with official_cache.anchored(path) as parent, parent.child("private", create=True) as cache:
            yield cache
        return
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        yield official_cache.Directory(path, fd, private=True)
    finally:
        os.close(fd)


class FakeGitHub:
    def __init__(self):
        self.refs = {"refs/heads/main": COMMIT}
        self.tags = {}
        self.row = None
        self.blobs = {}
        self.writes = []
        self.post_reply = None
        self.invocation = INVOCATION
        self.race_alias = False
        self.conclusion = "success"
        self.attempt_status = "completed"
        self.legacy = False
        self.rerun = False
        self.reads = []

    def ref(self, name):
        if name in self.refs:
            target = self.refs[name]
            return {"ref": name, "object": {"type": "tag" if target in self.tags else "commit", "sha": target}}
        raise protocol.GitHubError(404)

    def request(self, path, *, method="GET", payload=None, status=200):
        route = path.removeprefix(protocol.SLUG)
        if method != "GET":
            self.writes.append((method, route, payload))
        else:
            self.reads.append(route)
        if path == "/user":
            return {"id": 73, "login": "actor"}
        if route == "":
            return REPO
        if route == "/actions/workflows/publish.yml":
            return {"id": 51, "state": "active", "path": protocol.WORKFLOW}
        if route.endswith("/dispatches"):
            self.invocation = payload["inputs"]["invocation"]
            return self.post_reply() if callable(self.post_reply) else self.post_reply
        if route in {"/actions/runs/29", "/actions/runs/29/attempts/1"}:
            actor = {"id": 73, "login": "actor"}
            return {"id": 29, "workflow_id": 51, "repository": REPO, "head_repository": REPO,
                    "event": "workflow_dispatch", "head_branch": "main", "head_sha": COMMIT,
                    "run_attempt": 2 if route == "/actions/runs/29" and self.rerun else 1,
                    "actor": actor, "triggering_actor": actor,
                    "display_title": protocol.RUN_PREFIX + self.invocation if self.legacy else "Publish",
                    "path": protocol.WORKFLOW, "status": self.attempt_status,
                    "conclusion": self.conclusion, "html_url": f"https://github.com/{protocol.REPO}/actions/runs/29"}
        if route.startswith("/git/ref/"):
            return self.ref("refs/" + route.removeprefix("/git/ref/"))
        if route.startswith("/git/matching-refs/"):
            prefix = "refs/" + route.removeprefix("/git/matching-refs/")
            return [self.ref(ref) for ref in self.refs if ref.startswith(prefix)]
        if route == "/git/tags" and method == "POST":
            oid = protocol.sha256(protocol.encoded(payload))[:40]
            self.tags[oid] = {"sha": oid, "tag": payload["tag"], "message": payload["message"],
                              "object": {"sha": payload["object"], "type": payload["type"]}}
            return self.tags[oid].copy()
        if route.startswith("/git/tags/"):
            return self.tags[route.rsplit("/", 1)[1]].copy()
        if route == "/git/refs" and method == "POST":
            if payload["ref"] in self.refs:
                raise protocol.GitHubError(422)
            self.refs[payload["ref"]] = payload["sha"]
            return self.ref(payload["ref"])
        if route == "/releases" and method == "POST":
            assert payload["draft"] and not payload["prerelease"]
            self.row = {**payload, "assets": [], "id": 37, "published_at": None,
                        "html_url": f"https://github.com/{protocol.REPO}/releases/tag/{VERSION}"}
            return self.row.copy()
        if route == "/releases/37":
            if method == "PATCH":
                assert payload == {"draft": False} and len(self.row["assets"]) == 2
                self.row.update(draft=False, published_at="fixture")
                if self.race_alias:
                    self.refs[f"refs/tags/v{VERSION}"] = COMMIT
            return self.row.copy()
        if route.startswith("/releases/assets/"):
            return next(row.copy() for row in self.row["assets"] if row["id"] == int(route.split("/")[-1]))
        raise AssertionError((method, route))

    def upload(self, release, name, data):
        assert release == 37 and self.row["draft"]
        self.writes.append(("upload", name, len(data)))
        asset_id = len(self.blobs) + 101
        self.blobs[asset_id] = data
        row = {"id": asset_id, "name": name, "size": len(data), "state": "uploaded",
               "digest": "sha256:" + protocol.sha256(data)}
        self.row["assets"].append(row)
        return row.copy()

    def asset_bytes(self, asset_id, limit):
        assert len(self.blobs[asset_id]) <= limit
        return self.blobs[asset_id]

    def pages(self, route):
        if route == "releases":
            return iter([self.row] if self.row else [])
        if route == "tags":
            return iter({"name": ref.removeprefix("refs/tags/")} for ref in self.refs if ref.startswith("refs/tags/"))
        raise AssertionError(route)


def record():
    return {"invocation": INVOCATION, "main_sha": COMMIT, "workflow_id": 51,
            "run_id": 29, "actor_id": 73, "actor": "actor"}


def metadata():
    return {"schema_version": protocol.CLAIM_PROTOCOL, "repository": protocol.REPO, "repository_id": protocol.REPO_ID,
            "tag": VERSION, "version": VERSION, "commit": COMMIT, "workflow_id": 51,
            "invocation": INVOCATION, "run_id": 29, "attempt": 1, "archive_size": len(ARCHIVE),
            "archive_sha256": protocol.sha256(ARCHIVE), "source_sha256": "2" * 64, "runtime_manifest_sha256": "3" * 64}


class PublishSourceFixtures(unittest.TestCase):
    def verify_fixture(self, archive, identity):
        self.assertEqual(archive, ARCHIVE)
        self.assertEqual(identity["archive_sha256"], protocol.sha256(archive))

    def test_numeric_floor_next_patch_legacy_and_conflicts(self):
        f = protocol.version_for_publish
        self.assertEqual(f("0.1.39.dev1", {(0, 1, 9), (0, 1, 10)}, ["0.1.37"]), "0.1.39")
        self.assertEqual(f("0.1.39", {(0, 1, 41)}, []), "0.1.42")
        for tags in (["v0.1.39"], ["0.1.41"], ["v1.0.0"]):
            with self.assertRaisesRegex(ValueError, "orphan|occupied"):
                f("0.1.39", {}, tags)
        with self.assertRaisesRegex(ValueError, "newer than source"):
            f("0.1.39", {(0, 2, 0)}, [])
        with self.assertRaisesRegex(ValueError, "Unsupported"):
            f("0.1.39rc1", {}, [])
        with self.assertRaisesRegex(ValueError, "Conflicting"):
            list(protocol.stable_rows([{"tag_name": tag, "draft": False, "prerelease": False, "published_at": "fixture"}
                                       for tag in ("0.1.4", "v0.1.4")]))

    def test_single_claim_then_draft_readback_and_duplicate_first_run(self):
        api = FakeGitHub()
        workflow.produce(api, record(), metadata(), ARCHIVE)
        self.assertEqual(api.writes[0][1], "/git/tags")
        self.assertEqual(api.writes[1][2]["ref"], "refs/tags/" + protocol.CLAIMS + COMMIT)
        self.assertEqual(api.writes[2][2]["ref"], "refs/tags/" + VERSION)
        self.assertNotIn("refs/tags/" + protocol.MARKERS + INVOCATION, api.refs)
        self.assertEqual(api.writes[-1], ("PATCH", "/releases/37", {"draft": False}))
        prior = list(api.writes)
        with self.assertRaisesRegex(ValueError, "already claimed"):
            workflow.produce(api, {**record(), "run_id": 30}, metadata(), ARCHIVE)
        self.assertEqual(api.writes, prior)
        self.assertEqual(workflow.commit_evidence(api, COMMIT, self.verify_fixture)[0].keys(), {(0, 1, 40)})

    def test_ambiguous_claim_write_or_unverified_draft_stops(self):
        api = FakeGitHub()
        send = api.request

        def lose_response(path, **kwargs):
            value = send(path, **kwargs)
            if path.endswith("/git/refs"):
                raise ValueError("lost response")
            return value

        with patch.object(api, "request", side_effect=lose_response):
            with self.assertRaisesRegex(ValueError, "lost response"):
                workflow.produce(api, record(), metadata(), ARCHIVE)
        self.assertEqual(len(api.writes), 2)
        _, _, prior = workflow.commit_evidence(api, COMMIT, self.verify_fixture)
        self.assertEqual(prior["claim_run_id"], 29)
        self.assertEqual(prior["status"], "unresolved")
        api = FakeGitHub()
        with patch.object(api, "asset_bytes", return_value=b"changed"):
            with self.assertRaisesRegex(ValueError, "bytes mismatch"):
                workflow.produce(api, record(), metadata(), ARCHIVE)
        self.assertTrue(api.row["draft"])
        self.assertNotIn("PATCH", [action[0] for action in api.writes])

    def test_truncated_or_malformed_claim_create_receipts_stop_unbudgeted_producer(self):
        for route, count in (("/git/tags", 1), ("/git/refs", 2)):
            for read_error in (None, IncompleteRead, HTTPException):
                with self.subTest(route=route, read_error=read_error):
                    api, transport = FakeGitHub(), protocol.GitHub()
                    request = api.request
                    claim = "refs/tags/" + protocol.CLAIMS + COMMIT

                    def send(path, **kwargs):
                        receipt = request(path, **kwargs)
                        if path != protocol.SLUG + route or kwargs.get("method") != "POST":
                            return receipt
                        body = protocol.encoded(receipt)  # Parseable prefix despite the incomplete exchange.

                        def read(_size):
                            if read_error is not None:
                                raise read_error(body)
                            return body

                        @contextmanager
                        def reply(*_args, **_kwargs):
                            yield SimpleNamespace(status=201, length=None if read_error else len(body) + 1, read=read)

                        with patch.object(transport.opener, "open", side_effect=reply) as opened:
                            try:
                                return transport.request(path, **kwargs)
                            finally:
                                opened.assert_called_once()

                    with patch.object(api, "request", side_effect=send):
                        with self.assertRaisesRegex(ValueError, "operation is unconfirmed"):
                            workflow.produce(api, record(), metadata(), ARCHIVE)
                    self.assertEqual(len(api.writes), count)
                    self.assertNotIn("refs/tags/" + VERSION, api.refs)
                    self.assertIsNone(api.row)
                    if route == "/git/refs":
                        self.assertEqual(api.ref(claim)["object"]["type"], "tag")

    def test_competing_run_loses_create_after_negative_preflight(self):
        api = FakeGitHub()
        send = api.request
        other = {**record(), "run_id": 30, "invocation": "60d290f2-b706-41ae-9dfb-3fa14c1917ef"}
        claim = "refs/tags/" + protocol.CLAIMS + COMMIT
        winner_oid = "7" * 40
        api.tags[winner_oid] = {"sha": winner_oid, "tag": protocol.CLAIMS + COMMIT,
                                "message": protocol.claim_message(record(), VERSION),
                                "object": {"type": "commit", "sha": COMMIT}}

        def race(path, **kwargs):
            if path.endswith("/git/refs") and kwargs.get("payload", {}).get("ref") == claim:
                api.refs[claim] = winner_oid
            return send(path, **kwargs)

        with patch.object(api, "request", side_effect=race), self.assertRaises(protocol.GitHubError):
            workflow.produce(api, other, {**metadata(), "invocation": other["invocation"], "run_id": 30}, ARCHIVE)
        self.assertEqual(len(api.writes), 2)
        self.assertEqual(api.refs[claim], winner_oid)
        self.assertIsNone(api.row)

    def test_raced_alias_is_not_success_even_if_release_is_public(self):
        api = FakeGitHub()
        api.race_alias = True
        with self.assertRaisesRegex(ValueError, "tag alias"):
            workflow.produce(api, record(), metadata(), ARCHIVE)
        self.assertFalse(api.row["draft"])

    def test_public_release_does_not_clear_failed_or_cancelled_winning_attempt(self):
        api = FakeGitHub()
        workflow.produce(api, record(), metadata(), ARCHIVE)
        for conclusion in ("failure", "cancelled"):
            api.conclusion = conclusion
            _, _, prior = workflow.commit_evidence(api, COMMIT, self.verify_fixture)
            self.assertEqual(prior["status"], "unresolved")
            self.assertIn("Winning run 29 attempt 1 did not complete successfully", prior["reason"])

    def test_retained_exact_attempt_not_mutable_rerun_and_no_mixed_marker_fallback(self):
        api = FakeGitHub()
        workflow.produce(api, record(), metadata(), ARCHIVE)
        api.rerun = True
        api.reads.clear()
        identity, asset = protocol.verify_release(api, 37)
        self.assertEqual((identity["schema_version"], asset), (protocol.CLAIM_PROTOCOL, ARCHIVE))
        self.assertIn("/actions/runs/29/attempts/1", api.reads)
        self.assertNotIn("/actions/runs/29", api.reads)
        claim = "refs/tags/" + protocol.CLAIMS + COMMIT
        tag = api.tags[identity["claim_sha"]]
        for bad in ({**record(), "run_id": 30}, {**record(), "actor_id": 75}):
            tag["message"] = protocol.claim_message(bad, VERSION)
            with self.assertRaisesRegex(ValueError, "winning commit claim|not attributable"):
                protocol.verify_release(api, 37)
        tag["message"] = protocol.claim_message(record(), VERSION)
        claim_oid = api.refs.pop(claim)
        with self.assertRaises(protocol.GitHubError):
            protocol.verify_release(api, 37)
        api.refs[claim] = COMMIT
        with self.assertRaisesRegex(ValueError, "commit claim"):
            protocol.verify_release(api, 37)
        api.refs[claim] = claim_oid
        api.row["assets"].pop()
        with self.assertRaisesRegex(ValueError, "asset inventory"):
            protocol.verify_release(api, 37)

    @unittest.skipUnless(os.name == "posix", "fake updater cache uses POSIX anchoring")
    def test_updater_previews_new_format_using_shared_verifier(self):
        from ai_agent_fabric import official_stage as stage, project_update as transaction

        api = FakeGitHub()
        workflow.produce(api, record(), metadata(), ARCHIVE)
        api.rerun = True
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            target, cache = root / "target", root / "cache"
            target.mkdir(mode=0o700)
            cache.mkdir(mode=0o700)

            def stage_source(_root, project, identity, asset, receipt_key):
                self.assertEqual(project, target)
                self.assertIsNone(receipt_key)
                self.assertEqual((identity["schema_version"], identity["release_id"], asset),
                                 (protocol.CLAIM_PROTOCOL, 37, ARCHIVE))
                self.assertEqual(identity["claim_sha"], api.refs["refs/tags/" + protocol.CLAIMS + COMMIT])
                return nullcontext(SimpleNamespace(source=cache / "verified-source"))

            with patch.object(stage, "cache_root", side_effect=lambda **_: private_fixture(cache)), \
                    patch.object(stage, "_stage", side_effect=stage_source), \
                    patch.object(transaction, "project_update_preview",
                                 return_value={"preview_sha256": "c" * 64, "to_release": VERSION}):
                outcome = stage.official_update(target, command="update", preview=True, repair=False,
                                                digest=None, offline=False, runtime_root=root / "runtime", api=api)
            self.assertEqual(outcome["to_release"], VERSION)
            self.assertEqual(list(target.iterdir()), [])
            self.assertNotIn("/actions/runs/29", api.reads)
            earlier = {**api.row, "id": 36, "tag_name": "0.1.39",
                       "assets": [{**asset, "name": asset["name"].replace(VERSION, "0.1.39")}
                                  for asset in api.row["assets"]]}
            api.refs.pop("refs/tags/" + protocol.CLAIMS + COMMIT)
            with patch.object(stage, "cache_root", side_effect=lambda **_: private_fixture(cache)), \
                    patch.object(api, "pages", return_value=iter([earlier, api.row])), \
                    patch.object(stage, "_stage", side_effect=AssertionError("must not downgrade")):
                with self.assertRaises(protocol.GitHubError):
                    stage.official_update(target, command="update", preview=True, repair=False,
                                          digest=None, offline=False, runtime_root=root / "runtime", api=api)

    def test_independently_bound_legacy_formats_and_mixed_inventory(self):
        api = FakeGitHub()
        workflow.produce(api, record(), metadata(), ARCHIVE)
        new_row = api.row.copy()
        new_invocation = "60d290f2-b706-41ae-9dfb-3fa14c1917ef"
        legacy_version = "0.1.39"
        legacy_sha = "9" * 40
        legacy = {**metadata(), "schema_version": 1, "version": legacy_version,
                  "tag": legacy_version, "commit": legacy_sha, "invocation": new_invocation, "run_id": 28}
        api.refs["refs/tags/" + protocol.MARKERS + new_invocation] = legacy_sha
        api.refs["refs/tags/" + legacy_version] = legacy_sha
        api.row = {**new_row, "id": 36, "tag_name": legacy_version, "name": "AI Agent Fabric " + legacy_version,
                   "target_commitish": legacy_sha,
                   "body": protocol.managed_body(new_invocation, 28, 1), "assets": [],
                   "html_url": f"https://github.com/{protocol.REPO}/releases/tag/{legacy_version}"}
        api.row["draft"] = True
        # Reuse byte-exact fake upload metadata without invoking a producer.
        for name, blob in ((f"ai-agent-fabric-{legacy_version}.zip", ARCHIVE), (protocol.META, protocol.encoded(legacy))):
            api.upload(37, name, blob)
        api.row["draft"] = False
        send = api.request
        legacy_row = api.row

        def request(path, **kwargs):
            if path.endswith("/releases/36"):
                return legacy_row
            if path.endswith("/releases/37"):
                return new_row
            if path.endswith("/actions/runs/28/attempts/1"):
                data = send(path.replace("runs/28", "runs/29"), **kwargs)
                return {**data, "id": 28, "head_sha": legacy_sha,
                        "html_url": f"https://github.com/{protocol.REPO}/actions/runs/28",
                        "display_title": protocol.RUN_PREFIX + new_invocation if api.legacy else "Publish"}
            if "/releases/assets/" in path:
                return next(row for row in legacy_row["assets"] + new_row["assets"]
                            if row["id"] == int(path.rsplit("/", 1)[1]))
            return send(path, **kwargs)

        pages = api.pages
        with patch.object(api, "request", side_effect=request), \
                patch.object(api, "pages", side_effect=lambda route: iter([legacy_row, new_row])
                             if route == "releases" else pages(route)):
            with self.assertRaisesRegex(ValueError, "not attributable"):
                protocol.verify_release(api, 36)
            api.legacy = True
            stable, _, result = workflow.commit_evidence(api, legacy_sha, self.verify_fixture)
            self.assertEqual(set(stable), {(0, 1, 39), (0, 1, 40)})
            self.assertEqual(result["status"], "pre-existing")
            api.legacy = False
            oid = "5" * 40
            api.refs["refs/tags/" + protocol.MARKERS + new_invocation] = oid
            api.tags[oid] = {"sha": oid, "tag": protocol.MARKERS + new_invocation,
                             "message": protocol.marker_message({**record(), "invocation": new_invocation,
                                                                 "run_id": 28, "main_sha": legacy_sha}),
                             "object": {"type": "commit", "sha": legacy_sha}}
            meta_asset = next(asset for asset in legacy_row["assets"] if asset["name"] == protocol.META)
            updated = protocol.encoded({**legacy, "schema_version": 2, "marker_sha": oid})
            api.blobs[meta_asset["id"]] = updated
            meta_asset.update(size=len(updated), digest="sha256:" + protocol.sha256(updated))
            self.assertEqual(protocol.verify_release(api, 36)[0]["schema_version"], 2)
            api.refs["refs/tags/" + protocol.CLAIMS + legacy_sha] = oid
            with self.assertRaisesRegex(ValueError, "coexist with a commit claim"):
                protocol.verify_release(api, 36)

    def test_workflow_rejects_rerun_ref_and_sha_before_writes(self):
        api = FakeGitHub()
        api.attempt_status = "in_progress"
        env = {
            "PUBLISH_INVOCATION": INVOCATION, "PUBLISH_EXPECTED_MAIN_SHA": COMMIT, "GITHUB_SHA": COMMIT,
            "GITHUB_REPOSITORY": protocol.REPO, "GITHUB_REPOSITORY_ID": str(protocol.REPO_ID),
            "GITHUB_SERVER_URL": "https://github.com", "GITHUB_API_URL": "https://api.github.com",
            "GITHUB_REF": "refs/heads/main", "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_WORKFLOW_REF": f"{protocol.REPO}/{protocol.WORKFLOW}@refs/heads/main",
            "GITHUB_WORKFLOW_SHA": COMMIT, "GITHUB_RUN_ATTEMPT": "1", "GITHUB_RUN_ID": "29",
            "GITHUB_ACTOR_ID": "73", "GITHUB_ACTOR": "actor",
        }
        self.assertEqual(workflow.admit(api, env), record())
        for update in ({"GITHUB_RUN_ATTEMPT": "2"}, {"GITHUB_REF": "refs/heads/topic"}, {"GITHUB_SHA": "0" * 40}):
            with self.assertRaisesRegex(ValueError, "Unsupported Publish"):
                workflow.admit(api, {**env, **update})
        self.assertFalse(api.writes)

    def caller(self, api, *, proof=None, **options):
        where = Path.cwd()
        with patch.object(publish, "_checkout", return_value=(where, lambda sha: None)), \
                patch.object(publish, "verification_scratch", side_effect=lambda **_: nullcontext(None)), \
                patch.object(workflow, "verify_package", side_effect=lambda archive, identity, _:
                             (proof or self.verify_fixture)(archive, identity)), \
                patch.object(protocol.GitHub, "configured", return_value=api):
            return publish.publish(where, None, where, **options)

    def test_delayed_post_after_negative_read_and_restart_is_not_replayed(self):
        api = FakeGitHub()
        api.post_reply = lambda: (_ for _ in ()).throw(protocol.GitHubError(204))
        emitted = []
        result = self.caller(api, emit=emitted.append)
        self.assertIsNone(result["repository_observation"])
        self.assertEqual(emitted[0]["status"], "possibly-sent")
        self.assertEqual(len(api.writes), 1)
        self.assertIs(api.writes[0][2]["return_run_details"], True)
        api.refs["refs/heads/main"] = "9" * 40
        with tempfile.TemporaryDirectory() as folder:
            evidence = Path(folder) / "original-output.json"
            evidence.write_bytes(protocol.encoded(result))
            read_only = self.caller(api, prior_outcome=evidence)
            self.assertIsNone(read_only["repository_observation"])
            api.refs["refs/heads/main"] = COMMIT
            winning = {**record(), "invocation": result["invocation"]}
            workflow.produce(api, winning, {**metadata(), "invocation": result["invocation"]}, ARCHIVE)
            api.refs["refs/heads/main"] = "9" * 40
            before = list(api.writes)
            late = self.caller(api, prior_outcome=evidence)
            self.assertEqual(late["status"], "unresolved")
            self.assertNotIn("run_id", late)
            self.assertEqual(late["repository_observation"]["status"], "pre-existing")
            self.assertEqual(api.writes, before)

    def test_verified_repeat_is_read_only(self):
        api = FakeGitHub()
        result = self.caller(api, reconcile_only=True)
        self.assertIn("no dispatch requested", result["reason"])
        self.assertFalse(api.writes)
        workflow.produce(api, record(), metadata(), ARCHIVE)
        before = list(api.writes)
        result = self.caller(api)
        self.assertEqual(result["status"], "pre-existing")
        self.assertEqual(result["claim_run_id"], 29)
        self.assertNotIn("run_id", result)
        self.assertEqual(api.writes, before)

    def test_run_mismatch_is_unresolved_and_checkout_guard_precedes_provider(self):
        api = FakeGitHub()
        bad = {**record(), "actor_id": 74}
        self.assertIn("not attributable", publish.reconcile(api, bad, self.verify_fixture, polls=1)["reason"])
        with patch.object(publish, "_checkout", side_effect=ValueError("nonofficial origin")), \
                patch.object(protocol.GitHub, "configured") as provider:
            with self.assertRaisesRegex(ValueError, "nonofficial"):
                publish.publish(Path.cwd(), None, Path.cwd())
            provider.assert_not_called()

    def test_slow_body_cannot_extend_deadline_or_allow_following_read(self):
        api = protocol.GitHub()
        closed = Event()
        clock = SimpleNamespace(now=0)
        reads = []

        @contextmanager
        def open_response(request, *, timeout):
            def read1(_size):
                reads.append(timeout)
                clock.now += 1
                return b" "

            yield SimpleNamespace(status=200, length=None, read1=read1)

        def observe():
            try:
                api.request("/user")
            finally:
                try:
                    api.request(protocol.SLUG)
                except protocol.ObservationTimeout:
                    pass
                finally:
                    closed.set()

        with patch.object(api.opener, "open", side_effect=open_response) as opened, \
                patch.object(protocol, "monotonic", side_effect=lambda: clock.now):
            with self.assertRaisesRegex(protocol.ObservationTimeout, "deadline"):
                protocol.PublishObservation(seconds=3).run(observe)
            self.assertTrue(closed.wait(5))
        self.assertEqual(reads, [3, 3, 3])
        opened.assert_called_once()

    def test_blocked_response_cannot_hold_observer_past_budget(self):
        api = protocol.GitHub()
        release_body, exited = Event(), Event()

        @contextmanager
        def open_response(*_args, **_kwargs):
            def read1(_size):
                if not release_body.wait(5):
                    raise AssertionError("observer waited for the blocked body")
                return b""

            try:
                yield SimpleNamespace(status=200, length=None, read1=read1)
            finally:
                exited.set()

        with patch.object(api.opener, "open", side_effect=open_response):
            try:
                with self.assertRaisesRegex(protocol.ObservationTimeout, "deadline"):
                    protocol.PublishObservation(seconds=0.5).run(lambda: api.request("/user"))
            finally:
                release_body.set()
            self.assertTrue(exited.wait(5))

    def test_dispatch_trickle_or_incomplete_body_is_attributed_and_never_resent(self):
        receipt = protocol.encoded({"workflow_run_id": 29,
                                    "run_url": f"https://{protocol.HOST}{protocol.SLUG}/actions/runs/29",
                                    "html_url": f"https://github.com/{protocol.REPO}/actions/runs/29"})
        for mode, reason in (("trickle", "deadline"), ("short", "Incomplete Publish dispatch response"),
                             ("chunked", "Incomplete Publish dispatch response")):
            with self.subTest(mode=mode):
                api, transport = FakeGitHub(), protocol.GitHub()
                request = api.request
                clock = SimpleNamespace(now=0)
                chunks = iter([receipt, b""])
                emitted = []

                def send(path, **kwargs):
                    if kwargs.get("method") == "POST":
                        return transport.request(path, **kwargs)
                    return request(path, **kwargs)

                @contextmanager
                def open_response(_request, *, timeout):
                    def read1(_size):
                        if mode == "trickle":
                            clock.now += 5
                            return b" "
                        if mode == "chunked":
                            raise IncompleteRead(b"partial")
                        return next(chunks)

                    yield SimpleNamespace(status=200, length=None if mode != "short" else len(receipt) + 1,
                                          read1=read1)

                with patch.object(api, "request", side_effect=send), \
                        patch.object(transport.opener, "open", side_effect=open_response) as opened, \
                        patch.object(protocol, "monotonic", side_effect=lambda: clock.now):
                    result = self.caller(api, emit=emitted.append)
                self.assertEqual(len(emitted), 1)
                self.assertEqual((result["status"], result["invocation"], result["main_sha"],
                                  result["workflow_id"], result["actor_id"]),
                                 ("unresolved", emitted[0]["invocation"], COMMIT, 51, 73))
                self.assertIn(reason, result["reason"])
                self.assertNotIn("run_id", result)
                opened.assert_called_once()
                self.assertEqual(opened.call_args.args[0].get_method(), "POST")

    def test_follow_up_read_failure_preserves_dispatch_attribution(self):
        receipt = protocol.encoded({"workflow_run_id": 29,
                                    "run_url": f"https://{protocol.HOST}{protocol.SLUG}/actions/runs/29",
                                    "html_url": f"https://github.com/{protocol.REPO}/actions/runs/29"})
        for exact, read_error in ((False, None), (False, IncompleteRead), (True, HTTPException)):
            with self.subTest(exact=exact, read_error=read_error):
                api, transport = FakeGitHub(), protocol.GitHub()
                request = api.request
                methods, emitted = [], []
                follow_up = ("/actions/runs/29/attempts/1" if exact else
                             "/git/ref/tags/" + protocol.CLAIMS + COMMIT)

                def send(path, **kwargs):
                    if kwargs.get("method") == "POST" or (methods and path == protocol.SLUG + follow_up):
                        return transport.request(path, **kwargs)
                    return request(path, **kwargs)

                @contextmanager
                def open_response(req, *, timeout):
                    method = req.get_method()
                    methods.append(method)
                    body = receipt if method == "POST" else b"{}"
                    chunks = iter([body, b""])

                    def read1(_size):
                        if method == "GET" and read_error is not None:
                            raise read_error(b"partial")
                        return next(chunks)

                    yield SimpleNamespace(status=200, length=len(body) + (0 if exact else 1), read1=read1)

                with patch.object(api, "request", side_effect=send), \
                        patch.object(transport.opener, "open", side_effect=open_response):
                    result = self.caller(api, emit=emitted.append)
                self.assertEqual(methods, ["POST", "GET"])
                self.assertEqual((result["status"], result["invocation"], result["main_sha"],
                                  result["workflow_id"], result["actor_id"], result["actor"]),
                                 ("unresolved", emitted[0]["invocation"], COMMIT, 51, 73, "actor"))
                self.assertEqual(emitted[0]["status"], "possibly-sent")
                if exact:
                    self.assertEqual((result["run_id"], result["attempt"]), (29, 1))
                    self.assertEqual(emitted[1]["dispatch_receipt"], protocol.decoded(receipt))
                    self.assertIn("observation transport failed", result["reason"])
                else:
                    self.assertEqual(len(emitted), 1)
                    self.assertNotIn("run_id", result)
                    self.assertIn("no resend: Incomplete Publish dispatch response", result["reason"])
                    observed = result["repository_observation"]
                    self.assertEqual((observed["status"], observed["main_sha"]), ("unresolved", COMMIT))
                    self.assertIn("Incomplete Publish observation response", observed["reason"])

    def test_receipt_timeout_keeps_exact_context_without_fresh_observation_budget(self):
        api = FakeGitHub()
        api.post_reply = {"workflow_run_id": 29, "run_url": f"https://{protocol.HOST}{protocol.SLUG}/actions/runs/29",
                          "html_url": f"https://github.com/{protocol.REPO}/actions/runs/29"}
        request = api.request
        clock = SimpleNamespace(now=0)

        def slow_attempt(path, **kwargs):
            response = request(path, **kwargs)
            if path.endswith("/actions/runs/29/attempts/1"):
                clock.now += 3600
            return response

        with patch.object(api, "request", side_effect=slow_attempt), \
                patch.object(protocol, "monotonic", side_effect=lambda: clock.now):
            result = self.caller(api)
        self.assertEqual((result["status"], result["run_id"], result["attempt"]), ("unresolved", 29, 1))
        self.assertIn("deadline", result["reason"])
        self.assertIn("deadline", result["repository_observation"]["reason"])
        self.assertEqual(api.reads[-1], "/actions/runs/29/attempts/1")
        self.assertEqual(len(api.writes), 1)

    def test_zip_integrity_failures_are_attributable_unresolved(self):
        buffer = BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
            bundle.writestr("file", b"content")
        original = buffer.getvalue()
        central = original.index(b"PK\x01\x02")
        for offset, value, reason in ((30 + len("file"), 0x07, "malformed DEFLATE"),
                                      (central + 6, 0xff, "unsupported ZIP feature"),
                                      (central + 8, 0x20, "unsupported ZIP feature")):
            with self.subTest(offset=offset):
                api = FakeGitHub()
                damaged = bytearray(original)
                damaged[offset] = value
                archive = bytes(damaged)
                workflow.produce(api, record(), {**metadata(), "archive_size": len(archive),
                                                "archive_sha256": protocol.sha256(archive)}, archive)
                before = list(api.writes)

                def proof(blob, identity):
                    with tempfile.TemporaryDirectory() as directory:
                        workflow.verify_package(blob, identity, Path(directory))

                result = publish.reconcile(api, record(), proof, polls=1)
                self.assertEqual((result["status"], result["invocation"], result["main_sha"],
                                  result["run_id"], result["observed_release_ids"]),
                                 ("unresolved", INVOCATION, COMMIT, 29, [37]))
                self.assertIn("ZIP integrity failure: " + reason, result["reason"])
                observed = self.caller(api, reconcile_only=True, proof=proof)
                self.assertEqual((observed["status"], observed["main_sha"], observed["claim_invocation"]),
                                 ("unresolved", COMMIT, INVOCATION))
                self.assertNotIn("run_id", observed)
                self.assertIn("ZIP integrity failure: " + reason, observed["reason"])
                self.assertEqual(api.writes, before)

    def test_retained_identity_survives_provider_setup_failure_and_deadline(self):
        with tempfile.TemporaryDirectory() as folder:
            evidence = Path(folder) / "original-output.json"
            evidence.write_bytes(protocol.encoded({**record(), "status": "unresolved",
                                                   "dispatch_receipt": {"workflow_run_id": 29}}))
            where = evidence.parent
            for route, reason in ((None, "credential lookup failed"), (protocol.SLUG, "HTTP 503"),
                                  ("/user", "deadline")):
                with self.subTest(route=route):
                    api = FakeGitHub()
                    clock = SimpleNamespace(now=0)
                    emitted = []
                    request = api.request

                    def read(path, **kwargs):
                        if path == route == protocol.SLUG:
                            raise protocol.GitHubError(503)
                        response = request(path, **kwargs)
                        if path == route == "/user":
                            clock.now += 3600
                        return response

                    with patch.object(publish, "_checkout", return_value=(where, None)), \
                            patch.object(protocol, "monotonic", side_effect=lambda: clock.now), \
                            patch.object(api, "request", side_effect=read), \
                            patch.object(protocol.GitHub, "configured", return_value=api,
                                         side_effect=ValueError(reason) if route is None else None):
                        result = publish.publish(where, None, where, prior_outcome=evidence, emit=emitted.append)
                    self.assertEqual((result["status"], result["invocation"], result["main_sha"], result["dispatch"]),
                                     ("unresolved", INVOCATION, COMMIT, "not-sent"))
                    self.assertIn(reason, result["reason"])
                    self.assertNotIn("run_id", result)
                    self.assertNotIn("dispatch_receipt", result)
                    self.assertFalse(emitted)
                    self.assertFalse(api.writes)

    def test_unreadable_retained_output_and_visible_orphan_ref_never_send(self):
        api = FakeGitHub()
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(FileNotFoundError):
                self.caller(api, prior_outcome=Path(folder) / "missing.json")
        self.assertFalse(api.reads)
        api.refs["refs/tags/" + VERSION] = COMMIT
        outcome = self.caller(api)
        self.assertEqual(outcome["status"], "unresolved")
        self.assertIn("Unattributable numeric ref", outcome["reason"])
        self.assertFalse(api.writes)

    def test_repository_only_success_requires_package_proof(self):
        api = FakeGitHub()
        workflow.produce(api, record(), metadata(), ARCHIVE)
        before = list(api.writes)
        for reason in ("archive inventory mismatch", "source digest mismatch", "runtime manifest mismatch"):
            def fail(archive, identity):
                self.verify_fixture(archive, identity)
                raise ValueError(reason)

            result = self.caller(api, proof=fail)
            self.assertEqual(result["status"], "unresolved")
            self.assertEqual((result["claim_invocation"], result["observed_run_id"], result["observed_release_ids"]),
                             (INVOCATION, 29, [37]))
            self.assertTrue({"release", "release_id", "release_url", "version"}.isdisjoint(result))
            self.assertIn(reason, result["reason"])
            self.assertEqual(api.writes, before)

    def test_distinct_explicit_invocations_without_known_evidence_can_compete(self):
        api = FakeGitHub()
        api.post_reply = lambda: (_ for _ in ()).throw(protocol.GitHubError(204))
        first = self.caller(api)
        second = self.caller(api)
        self.assertNotEqual(first["invocation"], second["invocation"])
        self.assertEqual(len(api.writes), 2)
        self.assertTrue(all(route.endswith("/dispatches") for _, route, _ in api.writes))

    @unittest.skipUnless(os.name in ("posix", "nt"), "anchored release cache required")
    def test_verified_result_requires_exact_run_release_and_assets(self):
        api = FakeGitHub()
        workflow.produce(api, record(), metadata(), ARCHIVE)
        with tempfile.TemporaryDirectory() as folder, \
                private_fixture(Path(folder).resolve()) as cache, \
                patch.object(workflow, "unpack_package") as package_proof:
            def proof(archive, identity):
                with cache.scratch(".verify-") as scratch:
                    workflow.verify_package(archive, identity, scratch)

            result = publish.reconcile(api, record(), proof, polls=1)
        package_proof.assert_called_once()
        self.assertEqual(result["status"], "published")
        self.assertEqual(result["release_id"], 37)
        self.assertEqual(result["run_id"], 29)
        self.assertEqual(result["version"], VERSION)

    @unittest.skipUnless(os.name in ("posix", "nt"), "anchored release cache required")
    def test_unrelated_checkout_head_stops_before_reserving(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            origin = f"https://github.com/{protocol.REPO}.git"
            replies = [str(root), origin, origin, "9" * 40, COMMIT, "9" * 40]
            from subprocess import CompletedProcess
            with patch.object(publish.shutil, "which", return_value="git"), \
                    patch.object(publish.subprocess, "run", side_effect=[
                        CompletedProcess([], 0, stdout=reply) for reply in replies
                    ]):
                _, confirm_main = publish._checkout(root, None)
                with self.assertRaisesRegex(ValueError, "checked out at HEAD"):
                    confirm_main(COMMIT)
