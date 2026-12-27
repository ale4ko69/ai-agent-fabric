"""Fake local ledger, host and provider observations; no client or network calls."""

import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from ai_agent_fabric import memory
from ai_agent_fabric.delivery_github import DeliveryGit as RealDeliveryGit
from ai_agent_fabric.entrypoints import follow_observations, observe_tasks
from ai_agent_fabric.socrates import (
    ProviderOutcome, ProviderReservation, consume_delivery_action, coordinate_delivery, coordinate_pending,
    delivery_control, delivery_phase, _run_local, _send_remote,
)
from ai_agent_fabric.task_specs import create_task


class FakeProvider:
    """Independent native records; a matching PR or Fabric attempt is not a receipt."""
    def __init__(self):
        self.records = {}
        self.merge_fence = False
        self.send_allowed = True
        self.sent = []
        self.comparison = None
        self.main_reads = 0

    def current_comparison(self, expected, *, timeout):
        self.main_reads += 1
        return self.comparison or expected["comparison"]

    def prepare(self, phase, expected, *, timeout):
        target = expected["target"]
        if phase == "merge" and not self.merge_fence:
            return None
        return ProviderReservation(f"native-{phase}", target["repository"], target["delivery_actor"])

    def permits_send(self, phase, reservation, expected, *, timeout):
        return self.send_allowed and (phase != "merge" or self.merge_fence)

    def send(self, phase, reservation, expected, *, timeout):
        self.sent.append((phase, reservation.correlation))

    def outcome(self, phase, correlation, *, timeout):
        return self.records.get(correlation)


class ReportDrivenDeliveryTests(unittest.TestCase):
    task = "fake-delivery"
    base = "a" * 40
    head = "b" * 40
    integration = "c" * 40  # deliberately not the reviewed head
    diff = "d" * 64
    target = {"repository": "example/fake", "remote": "origin", "branch": "task/fake", "delivery_actor": "fake-worker"}

    def managed(self, context):
        self.addCleanup(context.__exit__, None, None, None)
        return context.__enter__()

    def setUp(self):
        self.root = Path(self.managed(tempfile.TemporaryDirectory())).resolve()
        self.package = create_task(self.root, "Fake delivery", "planned", self.task)
        memory.initialize(self.root)
        (self.root / ".agent-fabric/fabric-binding.json").write_text(json.dumps({
            "schema_version": 2, "fabric_release": "fixture", "client": "codex", "clients": ["codex", "copilot"],
            "profile": ".agent-fabric/profile.json", "project_overlay": ".agent-fabric/agents",
            "enabled_packs": [],
        }), encoding="utf-8")
        self.readiness = {"ready": True, "decision_source": "human"}
        self.managed(patch("ai_agent_fabric.memory.implementation_readiness", return_value=self.readiness))
        self.managed(patch("ai_agent_fabric.socrates.implementation_readiness", return_value=self.readiness))
        self.managed(patch("ai_agent_fabric.distribution.require_bound_project",
                           return_value={"release": "fixture", "clients": ["copilot", "codex"]}))
        self.actual_diff = self.managed(patch("ai_agent_fabric.socrates._actual_candidate", return_value=self.diff))
        self.provider = FakeProvider()
        self.managed(patch("ai_agent_fabric.socrates._provider", return_value=self.provider))
        self.managed(patch("ai_agent_fabric.delivery_github.DeliveryGit", side_effect=lambda root, **kw:
                           SimpleNamespace(local=self.local_git, freeze=self.local_freeze, initial=lambda *args: None)))
        self.freeze_writes = 0
        memory.activate_task_lifecycle(
            self.root, self.task, "Fake delivery", self.package.relative_to(self.root).as_posix(),
            ["implementation", "review", "validation", "close-out", "rollout"], "start",
        )
        self.thread, self.client = "worker-1", "copilot"
        memory.prepare_socrates_chat(self.root, self.task)
        memory.claim_socrates_chat(self.root, self.task, self.thread, client=self.client)
        self.revision = memory.delivery_revision(self.root, self.task)
        self.control("enroll", {"revision": self.revision})
        self.scope = {"target": self.target,
                      "actions": ["freeze", "publish", "pr", "merge", "sync", "cleanup", "read-remote-main"]}
        preview = self.control("authority-preview", self.scope)
        self.authority = self.control("authority-attest", {**self.scope, "scope_sha256": preview["scope_sha256"],
                                                          "owner_chat_reference": "fixture-owner-message"})
        self.raw = self.artifact("fake-provider.json", {"fixture": "corroboration-placeholder"})
        self.after = None
        self.count = 0
        self.candidate = {"base": self.base, "head": self.head, "diff_sha256": self.diff,
                          "comparison": self.base, "merge_base": self.base}
        self.delivery = {**self.candidate, "target": self.target}
        self.attempts = {}

    def control(self, operation, data):
        return delivery_control(self.root, self.task, self.client, self.thread, operation, data)

    def grant_effects_without_main_read(self):
        scope = {**self.scope, "actions": [a for a in self.scope["actions"] if a != "read-remote-main"]}
        preview = self.control("authority-preview", scope)
        self.control("authority-attest", {**scope, "scope_sha256": preview["scope_sha256"],
                                          "owner_chat_reference": "fixture-effects-only"})

    def local_git(self, phase, start, *, write=False):
        base = {"checkout": "main", "remote": "origin", "clean": True, "local_main": self.integration,
                "integration_commit": self.integration, "integration_in_main": True}
        return ({**base, "previous_main": self.base, "fast_forward_only": True}
                if phase == "sync" else {**base, "branch_absent": True})

    def local_freeze(self, start, *, write=False):
        if write:
            self.freeze_writes += 1
        return self.delivery

    def enable_pending(self):
        self.managed(patch("ai_agent_fabric.clients.detect_client", return_value=SimpleNamespace(candidates=("copilot",))))
        self.managed(patch("ai_agent_fabric.socrates.shutil.which", return_value="copilot"))

    def pending(self, data):
        return coordinate_pending(self.root, self.task, self.client, self.thread, data)

    def artifact(self, name, value):
        path = self.package / "evidence" / name
        contents = json.dumps(value).encode()
        path.write_bytes(contents)
        return {"path": path.relative_to(self.root).as_posix(), "sha256": hashlib.sha256(contents).hexdigest()}

    def data(self, phase, facts, *, operation="begin", status="completed", more=()):
        self.count += 1
        report_id = f"{phase}-{self.count}"
        observation = self.artifact(f"{report_id}-observation.json", {
            "task_id": self.task, "revision": self.revision, "phase": phase,
            "after": self.after, "operation": operation, "facts": facts,
        })
        data = {"phase": phase, "report_id": report_id, "after": self.after,
                "revision": self.revision, "facts": facts, "evidence": [observation, self.raw, *more]}
        if operation == "report":
            data["status"] = status
            if status == "blocked":
                data.update(reason="No attributable outcome yet", next_action="Reconcile read-only")
        return data

    def submit(self, data, operation="begin", *, thread=None):
        output = delivery_phase(self.root, self.task, self.client, thread or self.thread, operation, data)
        if not output["replay"]:
            self.after = data["report_id"]
        return output

    def begin(self, phase, facts, more=()):
        result = self.submit(self.data(phase, facts, more=more))
        self.assertTrue(result["dispatch"])
        attempt = result["report"]["attempt"]
        self.attempts[phase] = attempt
        if phase not in {"implementation", "review"}:
            self.assertTrue(self.consume(phase, attempt))
        if phase in {"freeze", "sync", "cleanup"}:
            _run_local(self.root, self.task, self.client, self.thread, result["report"], None)
        return attempt

    def consume(self, phase, attempt):
        return consume_delivery_action(self.root, self.task, self.client, self.thread, {"phase": phase, "attempt": attempt})

    def native_outcome(self, phase, facts):
        key = f"native-{phase}"
        self.provider.records[key] = ProviderOutcome(key, {k: v for k, v in facts.items() if k != "observed_attempt"})

    def complete(self, phase, attempt, facts, more=()):
        result = self.submit(self.data(phase, {**facts, "observed_attempt": attempt},
                                       operation="report", more=more), "report")
        return result["report"]

    def request(self, role, inputs=(), *, suffix=""):
        key = f"request-{role}{suffix}"
        memory.submit_request(self.root, {
            "idempotency_key": key, "session_id": self.task, "task_id": self.task,
            "agent": role, "scope_artifact": (self.package / "plan.md").relative_to(self.root).as_posix(),
            "input_artifacts": list(inputs), "required_outputs": [],
        }, thread_id=self.thread)
        return key

    def acknowledge(self, role, request, artifacts=(), *, already_dispatched=False):
        phase = "implementation" if role == "dev" else "review"
        if not already_dispatched:
            memory.mark_request_dispatched(self.root, request, session_id=self.task, thread_id=self.thread,
                                           delivery_attempt=self.attempts[phase])
        result = f"result-{request}"
        memory.submit_result(self.root, {
            "idempotency_key": result, "request_id": request, "session_id": self.task,
            "agent": role, "summary": "Fake specialist", "artifacts": list(artifacts), "findings": [], "decisions": [],
        })
        memory.acknowledge_result(self.root, result, session_id=self.task, thread_id=self.thread)
        return result

    def close(self, step):
        memory.advance_task_step(self.root, self.task, step, "done", self.raw["path"], "Fixture",
                                 thread_id=self.thread)

    def transfer(self, client="codex"):
        args = self.root, self.task, self.thread, "worker-2", client
        memory.transfer_socrates_chat(*args, expected=memory.transfer_socrates_chat(*args))
        self.thread, self.client = "worker-2", client

    def snapshot(self):
        return observe_tasks(self.root, [self.task])

    def reviewed(self):
        request = self.request("dev")
        attempt = self.begin("implementation", {"target": self.target, "base": self.base, "clean": True,
                                                "from_synced_main": True, "request_id": request})
        dev = self.artifact("dev-result.json", {"status": "implemented", "base": self.base, "diff_sha256": self.diff})
        self.complete("implementation", attempt, {"target": self.target, "base": self.base,
                      "diff_sha256": self.diff, "scope_verified": True, "result_id": self.acknowledge("dev", request, [dev])}, [dev])
        changes = {k: v for k, v in self.delivery.items() if k != "head"}
        frozen = self.complete("freeze", self.begin("freeze", changes), self.delivery)
        self.close("implementation")
        request = self.request("review", [frozen["evidence"][0]["path"]])
        attempt = self.begin("review", {**self.delivery, "request_id": request})
        verdict = self.artifact("review-verdict.json", {"verdict": "pass", **self.candidate})
        result = self.acknowledge("review", request, [verdict])
        self.complete("review", attempt, {"result_id": result}, [verdict])
        for step in ("review", "validation", "close-out"):
            self.close(step)

    def published(self):
        self.reviewed()
        with self.assertRaisesRegex(ValueError, "changed"):
            self.begin("publish", {**self.delivery, "head": "e" * 40, "safe_upstream": True})
        attempt = self.begin("publish", {**self.delivery, "safe_upstream": True})
        outcome = {"upstream": "origin/task/fake", "head": self.head, "repository": self.target["repository"]}
        self.native_outcome("publish", outcome)
        self.complete("publish", attempt, outcome)

    def test_pending_transfer_rechecks_completed_review_without_redispatch(self):
        self.enable_pending()
        self.reviewed()
        before = self.snapshot()["tasks"][0]["delivery_observation"]["report"]
        self.transfer("copilot")
        reads = self.provider.main_reads
        refreshed = self.pending({"action": "next"})
        self.assertEqual(refreshed["status"], "phase-completed")
        self.assertEqual(refreshed["report"]["after"], before["report_id"])
        for key in ("attempt", "facts", "evidence"):
            self.assertEqual(refreshed["report"][key], before[key])
        self.assertEqual(refreshed["report"]["claim"]["thread_id"], self.thread)
        self.assertEqual(self.provider.main_reads, reads + 1)
        next_step = self.pending({"action": "next"})
        self.assertEqual((next_step["status"], next_step["phase"]), ("preflight", "publish"))
        self.assertEqual(next_step["after"], refreshed["report"]["report_id"])
        self.assertEqual(self.provider.sent, [])

    def test_pending_transfer_preflights_fresh_review_against_changed_main(self):
        from ai_agent_fabric.delivery_github import GitHubDelivery

        self.enable_pending()
        self.reviewed()
        self.transfer("copilot")
        comparison = "e" * 40
        objects = self.root / "objects"
        objects.mkdir()
        values = {"objects": str(objects), "--show-object-format": "sha1"}
        git = SimpleNamespace(git=lambda *args: values[args[-1]], remaining=lambda: 1)
        provider = GitHubDelivery(self.root)
        calls = []

        def api(endpoint):
            self.assertEqual(endpoint, "git/ref/heads/main")
            calls.append("main")
            return {"ref": "refs/heads/main", "object": {"sha": comparison}}

        def git_run(args, **kwargs):
            if "fetch" in args:
                calls.append("fetch")
                self.assertEqual(args[-2:], ["https://github.com/example/fake.git", comparison])
                self.assertTrue({"--no-write-fetch-head", "--no-tags", "--refmap="} <= set(args))
                self.assertEqual(kwargs["env"]["GIT_OBJECT_DIRECTORY"], objects.as_posix())
            if "cat-file" in args:
                kind = "commit" if "fetch" in calls else "missing"
                return SimpleNamespace(stdout=f"{comparison} {kind}\n".encode())
            return SimpleNamespace(stdout=b"")

        context = (git, "example/fake", "origin", "task/fake", "fixture", api)
        with patch.object(self.provider, "current_comparison", provider.current_comparison), \
                patch.object(provider, "_context", return_value=context), \
                patch("ai_agent_fabric.delivery_github.shutil.which", return_value="git.exe"), \
                patch("ai_agent_fabric.delivery_github.subprocess.run", side_effect=git_run):
            preflight = self.pending({"action": "next"})
        self.assertEqual(calls, ["main", "fetch", "main", "main"])
        self.assertEqual((preflight["status"], preflight["phase"]), ("preflight", "review"))
        self.assertIs(preflight["fresh_review"], True)
        self.assertEqual(preflight["comparison"], comparison)
        self.assertEqual(preflight["after"], self.after)
        observation = self.snapshot()["tasks"][0]["delivery_observation"]
        self.assertEqual(observation["status"], "stale")
        self.assertEqual(observation["report"]["report_id"], self.after)
        self.assertEqual(self.provider.sent, [])

    def test_transferred_claim_can_report_only_the_exact_completed_review(self):
        self.reviewed()
        old = self.snapshot()["tasks"][0]["delivery_observation"]["report"]
        self.transfer()
        refresh = {key: old[key] for key in ("phase", "revision", "facts", "evidence", "status")}
        refresh.update(report_id="refresh-review", after=old["report_id"])
        with self.assertRaisesRegex(ValueError, "unchanged completed review"):
            self.submit({**refresh, "facts": {**old["facts"], "result_id": "different-result"}}, "report")
        accepted = self.submit(refresh, "report")
        self.assertFalse(accepted["dispatch"])
        self.assertEqual(accepted["report"]["attempt"], old["attempt"])
        self.assertTrue(self.submit(refresh, "report")["replay"])

    def pr_start(self):
        return {**self.delivery, "upstream": "origin/task/fake", "upstream_head": self.head, "existing_pr": False}

    def pr_facts(self):
        return {"head": self.head, "state": "open", "number": 7, "base": "main", "branch": self.target["branch"],
                "repository": self.target["repository"], "head_repository": self.target["repository"]}

    def test_positive_chain_and_distinct_merge_and_root_receipt(self):
        self.published()
        self.native_outcome("pr", self.pr_facts())
        pr = self.complete("pr", self.begin("pr", self.pr_start()), self.pr_facts())["facts"]
        start_merge = {**self.delivery, "pr": pr, "merge_mode": "direct", "gates_pass": True,
                       "match_head": self.head, "queued": False, "auto_merge": False}
        proof = self.artifact("merge-base-invariant.json", {
            "repository": self.target["repository"], "delivery_actor": self.target["delivery_actor"],
            "pr_number": 7, "base": "main", "source": self.target["branch"], "same_repository": True,
            "writable_destinations": ["main", "task/fake"], "cannot_target_source": True, "bypass": False,
            "server_enforced": True, "stable_through_merge": True, "provider_evidence": [self.raw],
        })
        with self.assertRaisesRegex(ValueError, "unsupported"):
            self.begin("merge", start_merge, [proof])
        self.provider.merge_fence = True
        with self.assertRaisesRegex(ValueError, "exact PR"):
            self.begin("merge", {**start_merge, "pr": {**pr, "base": "other"}}, [proof])
        attempt = self.begin("merge", start_merge, [proof])
        merged = {**pr, "state": "merged", "queued": False, "auto_merge": False,
                  "merged_by": self.target["delivery_actor"], "integration_commit": self.integration}
        queued = {**merged, "state": "open", "queued": True}
        self.native_outcome("merge", queued)
        with self.assertRaisesRegex(ValueError, "not an actual"):
            self.complete("merge", attempt, queued)
        self.native_outcome("merge", merged)
        self.complete("merge", attempt, merged)
        local = {"checkout": "main", "clean": True, "integration_commit": self.integration}
        start_sync = {**self.delivery, **local, "fast_forward_possible": True,
                      "checkout": self.target["branch"], "checkout_safe": True,
                      "local_main": self.base, "remote_main": self.integration}
        with self.assertRaisesRegex(ValueError, "dirty"):
            self.begin("sync", {**start_sync, "clean": False})
        with self.assertRaisesRegex(ValueError, "diverged"):
            self.begin("sync", {**start_sync, "fast_forward_possible": False})
        attempt = self.begin("sync", start_sync)
        outcome = {**local, "remote": "origin", "local_main": self.integration, "integration_in_main": True}
        self.complete("sync", attempt, {**outcome, "fast_forward_only": True, "previous_main": self.base})
        start_cleanup = {**self.delivery, **local, "integration_in_main": True,
                         "safe_branch_delete": True, "branch_head": self.head, "local_main": self.integration}
        with self.assertRaisesRegex(ValueError, "Safe cleanup"):
            self.begin("cleanup", {**start_cleanup, "safe_branch_delete": False})
        attempt = self.begin("cleanup", start_cleanup)
        self.complete("cleanup", attempt, {**outcome, "branch_absent": True})
        before = self.snapshot()
        self.assertEqual(before["observer"], "inactive")
        self.assertEqual(before["client_status"], "unknown")
        self.assertEqual(before["tasks"][0]["delivery_observation"]["next_action"], "root-report")
        with self.assertRaisesRegex(ValueError, "completed root-report"):
            self.close("rollout")
        final = {**self.delivery, "pr": pr, "integration_commit": self.integration,
                 "local_main": self.integration, "clean": True, "branch_absent": True}
        self.complete("root-report", self.begin("root-report", final), {**final, "worker_visible": True})
        observation = self.snapshot()["tasks"][0]["delivery_observation"]
        self.assertEqual((observation["next_action"], observation["root_receipt"]), ("root-read-and-report", "unconfirmed"))
        self.assertEqual(list(follow_observations(self.root, [self.task], polls=3, interval=0))[-1],
                         {"event": "final-worker-report-observed", "root_receipt": "unconfirmed"})

    def test_negative_lookup_does_not_release_attempt_even_after_transfer(self):
        self.published()
        data = self.data("pr", self.pr_start())
        result = self.submit(data)
        self.assertTrue(result["dispatch"])
        self.assertFalse(self.submit(data)["dispatch"])
        self.assertTrue(self.consume("pr", result["report"]["attempt"]))
        self.transfer()
        observed = self.snapshot()["tasks"][0]["delivery_observation"]
        self.assertEqual(observed["status"], "stale")
        key = result["report"]["attempt"]
        self.assertEqual(observed["unresolved_attempt"]["action_key"], key)
        self.submit(self.data("pr", {"match": "not-found"}, operation="report", status="blocked"), "report")
        with self.assertRaisesRegex(ValueError, "already reserved"):
            self.begin("pr", self.pr_start())
        # The independent provider resource exists and matches, but its request did not.
        self.provider.records["native-pr"] = ProviderOutcome("unrelated-native-request", self.pr_facts())
        with self.assertRaisesRegex(ValueError, "provider-authoritative correlation"):
            self.complete("pr", key, self.pr_facts())
        self.native_outcome("pr", self.pr_facts())
        adopted = self.complete("pr", key, self.pr_facts())
        self.assertEqual(adopted["claim"]["thread_id"], self.thread)
        self.assertIsNone(self.snapshot()["tasks"][0]["delivery_observation"]["unresolved_attempt"])

    def test_missing_report_mismatched_claim_revision_and_delegated_approval(self):
        observed = self.snapshot()["tasks"][0]["delivery_observation"]
        self.assertEqual(observed["status"], "unknown")
        request = self.request("dev")
        data = self.data("implementation", {"base": self.base, "target": self.target, "clean": True,
                                           "from_synced_main": True, "request_id": request})
        with self.assertRaises(PermissionError):
            self.submit(data, thread="not-the-claim")
        with self.assertRaisesRegex(ValueError, "human readiness"):
            self.submit({**data, "revision": {**self.revision, "plan_revision": 99}})
        self.readiness["decision_source"] = "delegated-root"
        with self.assertRaisesRegex(ValueError, "human readiness"):
            self.submit(data)

    def test_existing_dispatch_checks_reservation_readiness_and_nonempty_result(self):
        request = self.request("dev")
        def dispatch(attempt=None):
            return memory.mark_request_dispatched(self.root, request, session_id=self.task,
                                                   thread_id=self.thread, delivery_attempt=attempt)

        with self.assertRaisesRegex(ValueError, "reservation"):
            dispatch()
        attempt = self.begin("implementation", {"target": self.target, "base": self.base, "clean": True,
                                                "from_synced_main": True, "request_id": request})
        self.readiness["decision_source"] = "root"
        with self.assertRaisesRegex(ValueError, "human readiness"):
            dispatch(attempt)
        self.readiness["decision_source"] = "human"
        self.assertTrue(dispatch(attempt))
        self.assertFalse(dispatch(attempt))
        result = self.acknowledge("dev", request, already_dispatched=True)
        facts = {"target": self.target, "base": self.base, "scope_verified": True,
                 "diff_sha256": self.diff, "result_id": result}
        with self.assertRaisesRegex(ValueError, "nonempty specialist artifact"):
            self.complete("implementation", attempt, facts)
        self.actual_diff.return_value = "e" * 64
        with self.assertRaisesRegex(ValueError, "whole-branch candidate changed"):
            self.complete("implementation", attempt, facts)

    def test_exact_authority_revoked_between_reservation_and_effect(self):
        self.reviewed()
        with self.assertRaisesRegex(ValueError, "exact current"):
            self.control("authority-attest", {**self.scope, "scope_sha256": "0" * 64,
                                              "owner_chat_reference": "different-owner-message"})
        result = self.submit(self.data("publish", {**self.delivery, "safe_upstream": True}))
        self.control("authority-revoke", {"scope_sha256": self.authority["scope_sha256"],
                                          "authority_sequence": self.authority["sequence"],
                                          "owner_chat_reference": "fixture-owner-revocation"})
        with self.assertRaisesRegex(ValueError, "revoked"):
            self.consume("publish", result["report"]["attempt"])
        self.assertEqual(self.provider.sent, [])

    def test_a_provider_can_refuse_a_changed_constraint_at_the_send_boundary(self):
        self.published()
        self.native_outcome("pr", self.pr_facts())
        pr = self.complete("pr", self.begin("pr", self.pr_start()), self.pr_facts())["facts"]
        self.provider.merge_fence = True
        data = self.data("merge", {**self.delivery, "pr": pr, "merge_mode": "direct", "gates_pass": True,
                                   "match_head": self.head, "queued": False, "auto_merge": False})
        report = self.submit(data)["report"]
        self.provider.merge_fence = False
        with self.assertRaisesRegex(ValueError, "changed provider constraints"):
            self.consume("merge", report["attempt"])

    def test_bounded_drivers_follow_verified_reports_without_manual_ledger_steps(self):
        t = self
        t.provider.merge_fence = True
        local = {"checkout": "main", "clean": True, "integration_commit": t.integration}

        class Callbacks:
            done = {}
            local_calls = []

            def prepare(self, phase, snapshot, *, deadline):
                prior = snapshot["report"] or {}
                t.after = prior.get("report_id")
                if phase == "implementation":
                    facts = {"target": t.target, "base": t.base, "clean": True, "from_synced_main": True,
                             "request_id": t.request("dev")}
                elif phase == "freeze":
                    facts = {k: v for k, v in t.delivery.items() if k != "head"}
                elif phase == "review":
                    facts = {**t.delivery, "request_id": t.request("review", [prior["evidence"][0]["path"]])}
                elif phase == "publish":
                    t.close("validation")
                    t.close("close-out")
                    facts = {**t.delivery, "safe_upstream": True}
                elif phase == "pr":
                    facts = t.pr_start()
                elif phase == "merge":
                    self.pr = prior["facts"]
                    facts = {**t.delivery, "pr": self.pr, "merge_mode": "direct", "gates_pass": True,
                             "match_head": t.head, "queued": False, "auto_merge": False}
                elif phase == "sync":
                    facts = {**t.delivery, **local, "checkout_safe": True, "fast_forward_possible": True,
                             "local_main": t.base, "remote_main": t.integration}
                elif phase == "cleanup":
                    facts = {**t.delivery, **local, "integration_in_main": True,
                             "safe_branch_delete": True, "branch_head": t.head, "local_main": t.integration}
                else:
                    facts = {**t.delivery, "pr": self.pr, "integration_commit": t.integration,
                             "local_main": t.integration, "clean": True, "branch_absent": True}
                return t.data(phase, facts)

            def perform(self, reservation, *, deadline):
                phase, facts = reservation["phase"], reservation["facts"]
                self.local_calls.append(phase)
                refs = []
                if phase == "implementation":
                    refs = [t.artifact("driver-dev.json", {"status": "implemented", "base": t.base, "diff_sha256": t.diff})]
                    facts = {"target": t.target, "base": t.base, "diff_sha256": t.diff, "scope_verified": True,
                             "result_id": t.acknowledge("dev", facts["request_id"], refs, already_dispatched=True)}
                elif phase == "review":
                    refs = [t.artifact("driver-review.json", {"verdict": "pass", **t.candidate})]
                    facts = {"result_id": t.acknowledge("review", facts["request_id"], refs, already_dispatched=True)}
                else:
                    facts = {**facts, "worker_visible": True}
                self.done[phase] = facts, refs

            def inspect(self, reservation, *, deadline):
                phase = reservation["phase"]
                t.after = reservation["snapshot"]["report"]["report_id"]
                if phase in {"publish", "pr", "merge"}:
                    if (phase, f"native-{phase}") not in t.provider.sent:
                        return None
                    facts = {
                        "publish": {"upstream": "origin/task/fake", "head": t.head, "repository": t.target["repository"]},
                        "pr": t.pr_facts(),
                        "merge": {**t.pr_facts(), "state": "merged", "queued": False, "auto_merge": False,
                                  "merged_by": t.target["delivery_actor"], "integration_commit": t.integration},
                    }[phase]
                    t.native_outcome(phase, facts)
                    refs = []
                elif phase == "freeze":
                    facts, refs = t.local_freeze(reservation["facts"]), []
                elif phase in {"sync", "cleanup"}:
                    facts, refs = t.local_git(phase, reservation["facts"]), []
                else:
                    facts, refs = self.done[phase]
                return t.data(phase, {**facts, "observed_attempt": reservation["attempt"]}, operation="report", more=refs)

        callbacks = Callbacks()
        result = coordinate_delivery(self.root, self.task, self.client, self.thread, callbacks)
        self.assertEqual(result["status"], "worker-reported")
        self.assertEqual(callbacks.local_calls, ["implementation", "review", "root-report"])
        self.assertEqual(t.freeze_writes, 1)
        self.assertEqual([phase for phase, _ in self.provider.sent], ["publish", "pr", "merge"])
        self.assertEqual(coordinate_delivery(self.root, self.task, self.client, self.thread, callbacks)["status"], "worker-reported")
        self.assertEqual(len(self.provider.sent), 3)
        self.assertEqual(list(follow_observations(self.root, [self.task], polls=3, interval=0))[-1]["root_receipt"], "unconfirmed")

    def test_observer_budget_dedupe_and_unavailable_worker(self):
        updates = list(follow_observations(self.root, [self.task], polls=3, interval=0))
        self.assertEqual([event["event"] for event in updates], ["snapshot", "observation-budget-exhausted"])
        self.assertEqual(list(follow_observations(self.root, ["missing-task"], polls=3, interval=0))[-1]["event"],
                         "observation-unavailable")
        self.assertEqual(coordinate_delivery(self.root, self.task, self.client, self.thread, None)["status"], "unsupported")

    def test_driver_does_not_repeat_a_timed_out_handoff(self):
        t = self

        class Interrupted:
            sent = 0
            lookups = 0

            def prepare(self, phase, snapshot, *, deadline):
                return t.data(phase, {"target": t.target, "base": t.base, "clean": True,
                                      "from_synced_main": True, "request_id": t.request("dev")})

            def perform(self, reservation, *, deadline):
                self.sent += 1
                raise TimeoutError

            def inspect(self, reservation, *, deadline):
                self.lookups += 1
                return None

        interrupted = Interrupted()
        for _ in range(2):
            result = coordinate_delivery(self.root, self.task, self.client, self.thread, interrupted, checks=1)
            self.assertEqual(result["status"], "blocked")
        self.assertEqual((interrupted.sent, interrupted.lookups), (1, 1))

    def test_pending_cli_resumes_lifecycle_after_persisted_report_without_second_effect(self):
        self.enable_pending()
        self.assertEqual(self.pending({"action": "next"})["phase"], "implementation")
        key = self.request("dev")
        preflight = self.data("implementation", {"target": self.target, "base": self.base, "clean": True,
                                                 "from_synced_main": True, "request_id": key})
        issued = self.pending({"action": "start", "preflight": preflight})
        self.assertEqual((issued["status"], issued["request_id"]), ("invoke-specialist", key))
        repeated = self.pending({"action": "start", "preflight": preflight})
        self.assertEqual(repeated["status"], "reconcile-only")
        self.assertIn("already reserved", repeated["reason"])
        self.after = preflight["report_id"]
        proof = self.artifact("pending-dev.json", {"status": "implemented", "base": self.base, "diff_sha256": self.diff})
        result = self.acknowledge("dev", key, [proof], already_dispatched=True)
        facts = {"target": self.target, "base": self.base, "diff_sha256": self.diff, "scope_verified": True, "result_id": result}
        self.complete("implementation", issued["attempt"], facts, [proof])
        freeze = self.data("freeze", {k: v for k, v in self.delivery.items() if k != "head"})
        issued = self.pending({"action": "start", "preflight": freeze})
        self.assertEqual(issued["status"], "phase-completed")  # completion persists before step advance
        next_step = self.pending({"action": "next"})
        self.assertEqual((next_step["phase"], next_step["lifecycle_action"]), ("review", "review"))
        self.assertEqual(self.freeze_writes, 1)

    def test_exact_command_receipt_required_even_if_matching_pr_can_be_read(self):
        self.published()
        self.enable_pending()
        self.provider.send = lambda *a, **k: (_ for _ in ()).throw(TimeoutError())
        self.provider.confirm_receipt = self.managed(patch.object(
            self.provider, "confirm_receipt", create=True,
            return_value=ProviderOutcome("native-pr", self.pr_facts()),
        ))
        data = self.data("pr", self.pr_start())
        self.assertEqual(self.pending({"action": "start", "preflight": data})["status"], "reconcile-only")
        self.assertEqual(self.pending({"action": "next"})["status"], "reconcile-only")
        self.provider.confirm_receipt.assert_not_called()

    def test_exact_command_receipt_then_independent_observation(self):
        self.published()
        self.enable_pending()
        returned = self.pr_facts()
        self.provider.send = lambda *a, **k: returned.copy()
        confirmed = self.managed(patch.object(
            self.provider, "confirm_receipt", create=True,
            return_value=ProviderOutcome("native-pr", returned),
        ))
        result = self.pending({"action": "start", "preflight": self.data("pr", self.pr_start())})
        self.assertEqual((result["status"], result["report"]["facts"]["number"]), ("phase-completed", 7))
        self.assertEqual(confirmed.call_count, 2)
        result = self.pending({"action": "next"})
        self.assertEqual((result["status"], result["phase"]), ("preflight", "merge"))

    def test_same_patch_new_tip_requires_a_distinct_review_and_keeps_history(self):
        self.reviewed()
        old = self.attempts["review"]
        self.enable_pending()
        self.actual_diff.side_effect = lambda *a, **kw: self.diff if len(a) < 5 or a[4] == self.integration else "0" * 64
        self.assertTrue(self.pending({"action": "next"})["fresh_review"])
        observation = (self.package / "evidence" / f"review-{self.count + 1}-observation.json").relative_to(self.root).as_posix()
        with memory.delivery_write(self.root, self.task, self.client, self.thread) as (connection, _):
            frozen = next(r for r in memory.delivery_reports(connection, self.task) if r["phase"] == "freeze" and r["status"] == "completed")
            freeze = frozen["evidence"][0]
        request = self.request("review", [freeze["path"], observation], suffix="-fresh")
        candidate = {**self.candidate, "head": self.integration}
        preflight = self.data("review", {**candidate, "target": self.target, "fresh_review": True, "request_id": request})
        reads = self.provider.main_reads
        with patch("ai_agent_fabric.socrates.delivery_authority_event", return_value=None):
            with self.assertRaisesRegex(ValueError, "missing or revoked"):
                self.submit(preflight)
        self.assertEqual(self.provider.main_reads, reads)
        self.provider.comparison = self.integration
        with self.assertRaisesRegex(ValueError, "current remote main"):
            self.submit(preflight)
        self.provider.comparison = self.base
        attempt = self.submit(preflight)["report"]["attempt"]
        self.attempts["review"] = attempt
        self.assertNotEqual(attempt, old)
        proof = self.artifact("fresh-review.json", {"verdict": "pass", **candidate})
        reads = self.provider.main_reads
        with patch("ai_agent_fabric.socrates.delivery_authority_event",
                   return_value={**self.authority, "sequence": self.authority["sequence"] + 1}):
            with self.assertRaisesRegex(ValueError, "read authority changed"):
                self.acknowledge("review", request, [proof])
        self.assertEqual(self.provider.main_reads, reads)
        self.provider.comparison = self.integration
        with self.assertRaisesRegex(ValueError, "current remote main"):
            self.acknowledge("review", request, [proof])
        self.provider.comparison = self.base
        result = self.acknowledge("review", request, [proof])
        reads = self.provider.main_reads
        with patch("ai_agent_fabric.socrates.delivery_authority_event", return_value=None):
            with self.assertRaisesRegex(ValueError, "missing or revoked"):
                self.complete("review", attempt, {"result_id": result}, [proof])
        self.assertEqual(self.provider.main_reads, reads)
        self.provider.comparison = self.integration
        with self.assertRaisesRegex(ValueError, "current remote main"):
            self.complete("review", attempt, {"result_id": result}, [proof])
        self.provider.comparison = self.base
        self.complete("review", attempt, {"result_id": result}, [proof])
        self.assertEqual(self.pending({"action": "next"})["phase"], "publish")
        with memory.delivery_write(self.root, self.task, self.client, self.thread) as (connection, _):
            self.assertIsNotNone(memory.delivery_intent(connection, self.task, f"review:{old}"))

    def test_post_review_and_root_do_not_read_without_exact_read_action(self):
        self.reviewed()
        self.enable_pending()
        self.grant_effects_without_main_read()
        reads = self.provider.main_reads
        self.snapshot()
        stopped = self.pending({"action": "next"})
        self.assertEqual((stopped["status"], stopped["phase"]), ("blocked", "publish"))
        self.assertIn("outside exact scope", stopped["reason"])
        self.assertEqual(self.provider.main_reads, reads)

    def test_direct_start_and_raw_begin_require_read_grant_before_provider_access(self):
        self.reviewed()
        self.enable_pending()
        self.grant_effects_without_main_read()
        start = self.data("publish", {**self.delivery, "safe_upstream": True})
        with patch.object(self.provider, "prepare", wraps=self.provider.prepare) as prepare, \
                patch.object(self.provider, "send", wraps=self.provider.send) as send:
            with self.assertRaisesRegex(ValueError, "requires read-remote-main"):
                self.submit(start)
            result = self.pending({"action": "start", "preflight": start})
            self.assertEqual((result["status"], result["phase"], result["attempt"]), ("blocked", "publish", None))
            self.assertIn("requires read-remote-main", result["reason"])
            self.assertIsNone(memory.read_delivery_intent(self.root, self.task, "publish"))
            prepare.assert_not_called()
            send.assert_not_called()

    def test_merge_confirmation_after_grant_change_never_calls_provider_without_read_access(self):
        self.published()
        self.enable_pending()
        self.native_outcome("pr", self.pr_facts())
        pr = self.complete("pr", self.begin("pr", self.pr_start()), self.pr_facts())["facts"]
        self.provider.merge_fence = True
        start = {**self.delivery, "pr": pr, "merge_mode": "direct", "gates_pass": True,
                 "match_head": self.head, "queued": False, "auto_merge": False}
        attempt = self.begin("merge", start)
        intent = memory.read_delivery_intent(self.root, self.task, "merge")
        receipt = {"number": 7, "integration_commit": self.integration, "merge_method": "merge"}
        with patch.object(self.provider, "send", return_value=receipt) as sent:
            _send_remote(self.root, self.task, self.client, self.thread, intent, timeout=1)
            sent.assert_called_once()
        self.grant_effects_without_main_read()
        merged = {**pr, "state": "merged", "queued": False, "auto_merge": False,
                  "merged_by": self.target["delivery_actor"], "integration_commit": self.integration}
        with patch.object(self.provider, "confirm_receipt", create=True) as confirm:
            result = self.pending({"action": "next"})
            self.assertEqual((result["status"], result["attempt"]), ("reconcile-only", attempt))
            self.assertIn("requires read-remote-main", result["reason"])
            with self.assertRaisesRegex(ValueError, "requires read-remote-main"):
                self.complete("merge", attempt, merged)
            confirm.assert_not_called()

    def test_coordinator_records_unsupported_before_reservation_and_after_send_admission(self):
        from ai_agent_fabric.socrates import DeliveryUnsupported

        self.published()
        self.enable_pending()
        self.native_outcome("pr", self.pr_facts())
        pr = self.complete("pr", self.begin("pr", self.pr_start()), self.pr_facts())["facts"]
        self.provider.merge_fence = True
        start = self.data("merge", {**self.delivery, "pr": pr, "merge_mode": "direct", "gates_pass": True,
                                   "match_head": self.head, "queued": False, "auto_merge": False})
        reason = "Direct merge unsupported for example/fake: scoped credential cannot read applicable main ruleset 41 bypass actors"
        with patch.object(self.provider, "prepare", side_effect=DeliveryUnsupported(reason)):
            result = self.pending({"action": "start", "preflight": start})
            self.assertEqual((result["status"], result["capability"], result["reason"]), ("unsupported", "unsupported", reason))
            self.assertIsNone(result["attempt"])
        with patch.object(self.provider, "send", side_effect=DeliveryUnsupported(reason)) as send:
            result = self.pending({"action": "start", "preflight": start})
            self.assertEqual((result["status"], result["capability"], result["reason"]), ("reconcile-only", "unsupported", reason))
            self.assertIsNotNone(result["attempt"])
            self.assertEqual(self.snapshot()["tasks"][0]["delivery_observation"]["driver"]["stop"], result)
            self.pending({"action": "start", "preflight": start})
            send.assert_called_once()

    def test_actor_mismatch_stops_before_any_remote_effect(self):
        from ai_agent_fabric.delivery_github import GitHubDelivery

        provider = GitHubDelivery(self.root)
        git = SimpleNamespace(target=lambda target: ("example/fake", "origin", "task/fake"), remaining=lambda: 1)
        with patch("ai_agent_fabric.delivery_github.DeliveryGit", return_value=git), \
                patch.object(provider, "_credential", return_value="fixture"), \
                patch.object(provider, "_api", return_value={"login": "wrong-user"}) as api, \
                patch.object(provider, "_push") as push:
            with self.assertRaisesRegex(ValueError, "actor does not match"):
                provider.send("publish", ProviderReservation("fixture", "example/fake", "fake-worker"), self.delivery, timeout=1)
            push.assert_not_called()
            api.assert_called_once_with("user", timeout=1, token="fixture")

    def test_scoped_push_uses_one_object_ref_and_keeps_the_token_out_of_argv(self):
        from ai_agent_fabric.delivery_github import GitHubDelivery

        objects = self.root / "objects"
        objects.mkdir()
        values = {"hooks/pre-push": str(self.root / "pre-push"), "objects": str(objects),
                  "--show-object-format": "sha1", "--is-shallow-repository": "false"}
        git = SimpleNamespace(git=lambda *args: values[args[-1]], remaining=lambda: 1, environment=None)
        token = "fake_credential_only_for_fixture"
        with patch.dict("os.environ", {"GIT_TRACE": "1", "HTTPS_PROXY": "fixture-proxy"}), \
                patch("ai_agent_fabric.delivery_github.shutil.which", return_value="git.exe"), \
                patch("ai_agent_fabric.delivery_github._git", return_value=b""), \
                patch("ai_agent_fabric.delivery_github.subprocess.run") as run:
            provider = GitHubDelivery(self.root)
            with self.assertRaisesRegex(ValueError, "branch is absent"):
                provider._push(git, "example/fake", "task/fake", self.delivery, token,
                               lambda *a, **kw: [{"ref": "refs/heads/task/fake-other"}])
            self.assertFalse(any("push" in call.args[0] for call in run.call_args_list))
            run.reset_mock()

            def exact_ref(endpoint, *, complete):
                self.assertEqual(run.call_count, 1)  # Isolated init completed; push has not started.
                self.assertEqual(endpoint, "git/matching-refs/heads/task/fake")
                self.assertTrue(complete)
                return [{"ref": "refs/heads/task/fake", "object": {"type": "commit", "sha": self.base}}]

            provider._push(git, "example/fake", "task/fake", self.delivery, token, exact_ref)
            args, kwargs = run.call_args
            self.assertNotIn(token, repr(args))
            self.assertEqual(args[0][-2:], ["https://github.com/example/fake.git", f"{self.head}:refs/heads/task/fake"])
            self.assertTrue({"--no-force", "--no-mirror", "--no-follow-tags", "--recurse-submodules=no"} <= set(args[0]))
            self.assertNotIn("GIT_TRACE", kwargs["env"])
            self.assertNotIn("HTTPS_PROXY", kwargs["env"])
            self.assertEqual(kwargs["env"]["HOME"], kwargs["env"]["CURL_HOME"])

    def test_pr_and_integration_observations_reject_drift_and_check_merge_methods(self):
        from ai_agent_fabric.delivery_github import GitHubDelivery

        provider = GitHubDelivery(self.root)
        repo = {"full_name": "example/fake"}
        open_pr = {"state": "open", "number": 7, "head": {"ref": "task/fake", "sha": self.head, "repo": repo},
                   "base": {"ref": "main", "repo": repo}}
        expected = {**self.delivery, "pr": self.pr_facts()}
        with self.assertRaisesRegex(ValueError, "source/head"):
            provider._pr({**open_pr, "head": {**open_pr["head"], "sha": self.integration}}, expected)
        merged_pr = {**open_pr, "state": "closed", "merged": True, "merged_at": "fixture",
                     "merge_commit_sha": self.integration, "merged_by": {"login": "fake-worker"}}
        records = {"pulls/7": merged_pr,
                   "git/ref/heads/main": {"ref": "refs/heads/main", "object": {"sha": self.integration}},
                   f"compare/{self.integration}...{self.integration}": {
                       "status": "identical", "merge_base_commit": {"sha": self.integration}},
                   f"compare/{self.base}...{self.head}?per_page=1": {"ahead_by": 2}}
        for method in ("merge", "squash", "rebase"):
            with self.subTest(method=method):
                parents = [self.base, self.head] if method == "merge" else [self.base]
                middle = "e" * 40
                if method == "rebase":
                    parents = [middle]
                original = {"sha": self.integration, "parents": [{"sha": sha} for sha in parents]}
                records[f"git/commits/{self.integration}"] = original
                records[f"compare/{self.base}...{self.integration}?per_page=64"] = {
                    "ahead_by": 2, "status": "ahead", "merge_base_commit": {"sha": self.base}, "commits": [
                        {"sha": middle, "parents": [{"sha": self.base}]},
                        {"sha": self.integration, "parents": [{"sha": middle}]}]}
                receipt = {"number": 7, "integration_commit": self.integration, "merge_method": method}
                scope = {**expected, "merge_method": method}
                final = provider._integration(records.__getitem__, scope, receipt)
                self.assertEqual((final["integration_base"], final["integration_commit"]), (self.base, self.integration))
                records["pulls/7"] = {**merged_pr, "base": {**merged_pr["base"], "ref": "retargeted"}}
                with self.assertRaisesRegex(ValueError, "repository/base"):
                    provider._integration(records.__getitem__, scope, receipt)
                records["pulls/7"] = merged_pr

    def test_direct_requests_use_branch_create_or_preexisting_reads_and_expected_head_merge(self):
        from ai_agent_fabric.delivery_github import GitHubDelivery

        provider = GitHubDelivery(self.root)
        repo = {"full_name": "example/fake"}
        raw = {"number": 7, "state": "open", "head": {"ref": "task/fake", "sha": self.head, "repo": repo},
               "base": {"ref": "main", "repo": repo}, "user": {"login": "fake-worker"},
               "url": "https://api.github.com/repos/example/fake/pulls/7"}
        reservation = ProviderReservation("invocation", "example/fake", "fake-worker")
        with patch.object(provider, "_context") as ctx, patch.object(provider, "_preflight", return_value=None) as check:
            api = self.managed(patch.object(provider, "_api", return_value=raw))
            ctx.return_value = (None, "example/fake", "origin", "task/fake", "fixture", api)
            created = provider.send("pr", reservation, self.delivery, timeout=1)
            self.assertTrue(created["matches_expected"])
            self.assertEqual(created["provenance"], "created")
            self.assertEqual(created["pr_ref"], raw["url"])
            api.assert_called_once_with("pulls", method="POST", body={
                "title": "Deliver task/fake", "head": "task/fake", "base": "main", "draft": False})
            api.reset_mock()
            check.return_value = 7
            existing = ProviderReservation("existing", "example/fake", "fake-worker", 7)
            self.assertEqual(provider.send("pr", existing, self.delivery, timeout=1)["provenance"], "pre-existing")
            api.assert_called_once_with("pulls/7")
            api.reset_mock()
            check.return_value = None
            api.return_value = {"merged": False}
            with self.assertRaisesRegex(ValueError, "successful integration"):
                provider.send("merge", reservation, {**self.delivery, "pr": self.pr_facts()}, timeout=1)
            api.assert_called_once_with("pulls/7/merge", method="PUT", body={"sha": self.head, "merge_method": "merge"})

    def test_pr_receipt_reads_actual_pr_before_any_branch_or_upstream_check(self):
        from ai_agent_fabric.delivery_github import GitHubDelivery

        provider = GitHubDelivery(self.root)
        url = "https://api.github.com/repos/example/fake/pulls/7"
        repo = {"full_name": "example/fake"}
        raw = {"number": 7, "state": "open", "head": {"ref": "task/fake", "sha": self.integration, "repo": repo},
               "base": {"ref": "main", "repo": repo}, "user": {"login": "fake-worker"}, "url": url}
        with patch.object(provider, "_api", return_value=raw) as api, \
                patch.object(provider, "_context", return_value=(None, "example/fake", "origin", "task/fake", "fixture", api)), \
                patch.object(provider, "_upstream", side_effect=ValueError("local tip drift")) as upstream:
            receipt = {"number": 7, "pr_ref": url, "matches_expected": True, "provenance": "created"}
            with self.assertRaisesRegex(ValueError, f"PR #7 readback mismatches.*{self.integration}"):
                provider.confirm_receipt("pr", "invocation", receipt, self.delivery, timeout=1)
            api.assert_called_once_with("pulls/7")
            upstream.assert_not_called()

    def test_merge_only_inspects_effective_main_rules_and_relevant_bypass(self):
        from ai_agent_fabric.delivery_github import GitHubDelivery, _GitHubHTTPError
        from ai_agent_fabric.socrates import DeliveryUnsupported

        provider = GitHubDelivery(self.root)
        repo = {"full_name": "example/fake"}
        records = {
            "": {**repo, "allow_merge_merge": True, "owner": {"type": "User"},
                 "permissions": {"admin": False, "maintain": False, "push": True}},
            "collaborators/fake-worker/permission": {"permission": "write", "role_name": "write",
                                                    "user": {"login": "fake-worker"}},
            "rules/branches/main?per_page=100": [{"type": "pull_request", "ruleset_id": 41}],
            "rulesets/41?includes_parents=true": {"id": 41, "enforcement": "active",
                                                 "bypass_actors": [{"actor_type": "Integration"}]},
            "branches/main": {"name": "main", "commit": {"sha": self.base}, "protected": True},
            "branches/main/protection": {"required_pull_request_reviews": {"bypass_pull_request_allowances": {
                "users": [{"login": "someone-else"}]}}},
            "pulls/7": {"number": 7, "state": "open", "head": {"ref": "task/fake", "sha": self.head, "repo": repo},
                        "base": {"ref": "main", "sha": self.base, "repo": repo}, "draft": False, "auto_merge": None,
                        "mergeable": True, "mergeable_state": "clean"},
        }

        def api(endpoint, **kwargs):
            value = records[endpoint]  # Unexpected off-branch or repository-wide lookup fails.
            if isinstance(value, Exception):
                raise value
            return value

        expected = {**self.delivery, "pr": self.pr_facts()}
        provider._merge_preflight(api, "example/fake", expected, personal_token=True)
        with self.assertRaisesRegex(ValueError, "applicability to the actor is unresolved"):
            provider._merge_preflight(api, "example/fake", expected, personal_token=False)
        records["branches/main/protection"] = {"required_pull_request_reviews": {"bypass_pull_request_allowances": {
            "users": [{"login": "fake-worker"}]}}}
        with self.assertRaisesRegex(ValueError, "applies to the actor"):
            provider._merge_preflight(api, "example/fake", expected, personal_token=True)
        for failure in (_GitHubHTTPError("GET", 404), ValueError("GitHub GET timed out")):
            records["branches/main/protection"] = failure
            with self.assertRaisesRegex(ValueError, "could not inspect classic main protection"):
                provider._merge_preflight(api, "example/fake", expected, personal_token=True)
        records["branches/main/protection"] = _GitHubHTTPError("GET", 404, branch_unprotected=True)
        provider._merge_preflight(api, "example/fake", expected, personal_token=True)
        records["rulesets/41?includes_parents=true"] = {"id": 41, "enforcement": "active"}
        with self.assertRaisesRegex(DeliveryUnsupported, "unsupported for example/fake.*ruleset 41 bypass actors"):
            provider._merge_preflight(api, "example/fake", expected, personal_token=True)
        for code in (401, 403, 404):
            records["rulesets/41?includes_parents=true"] = _GitHubHTTPError("GET", code)
            with self.assertRaisesRegex(DeliveryUnsupported, f"unsupported for example/fake.*HTTP {code}"):
                provider._merge_preflight(api, "example/fake", expected, personal_token=True)
        for error in (_GitHubHTTPError("GET", 403, rate_limited=True), ValueError("GitHub GET timed out"),
                      ValueError("GitHub GET transport failed")):
            records["rulesets/41?includes_parents=true"] = error
            with self.assertRaisesRegex(ValueError, "could not inspect applicable main ruleset") as failure:
                provider._merge_preflight(api, "example/fake", expected, personal_token=True)
            self.assertNotIsInstance(failure.exception, DeliveryUnsupported)
            self.assertIn(str(error), str(failure.exception))
        records["rules/branches/main?per_page=100"] = []
        del records["rulesets/41?includes_parents=true"]
        provider._merge_preflight(api, "example/fake", expected, personal_token=True)

    def test_policy_transport_distinguishes_plain_404_from_explicit_unprotected(self):
        from ai_agent_fabric.delivery_github import GitHubDelivery, _GitHubHTTPError

        provider = GitHubDelivery(self.root)
        endpoint = "repos/example/fake/branches/main/protection"
        with patch("ai_agent_fabric.delivery_github.shutil.which", return_value="gh.exe"), \
                patch("ai_agent_fabric.delivery_github.subprocess.run") as run:
            for message, absence in (("Not Found", False), ("Branch not protected", True)):
                run.return_value = SimpleNamespace(
                    returncode=1, stdout=b"HTTP/2.0 404 Not Found\r\nContent-Type: application/json\r\n\r\n"
                    + json.dumps({"message": message}).encode())
                with self.assertRaises(_GitHubHTTPError) as failure:
                    provider._api(endpoint, timeout=1, token="fixture")
                self.assertIs(failure.exception.branch_unprotected, absence)
            run.return_value = SimpleNamespace(
                returncode=1, stdout=b"HTTP/2.0 403 Forbidden\r\nRetry-After: 60\r\n\r\n{}")
            with self.assertRaisesRegex(_GitHubHTTPError, "rate limited") as failure:
                provider._api(endpoint, timeout=1, token="fixture")
            self.assertTrue(failure.exception.rate_limited)

    def test_dirty_or_diverged_main_stops_before_any_checkout_or_fast_forward(self):
        git = object.__new__(RealDeliveryGit)
        git.target = lambda target: ("example/fake", "origin", "task/fake")
        git.tip = lambda *a: self.integration
        git.oid = lambda ref: self.integration if ref == "FETCH_HEAD" else self.base
        start = {**self.delivery, "integration_commit": self.integration, "local_main": self.base,
                 "remote_main": self.integration}
        calls = []

        def command(*args):
            calls.append(args)
            return "dirty" if args[0] == "status" else ""

        git.git = command
        with self.assertRaisesRegex(ValueError, "Worktree is not clean"):
            git.local("sync", start, write=True)
        self.assertEqual([cmd[0] for cmd in calls], ["status"])
        calls.clear()
        git.clean_branch = lambda: "refs/heads/main"

        def diverged(*args):
            raise ValueError("not a fast-forward")

        git.ancestor = diverged
        with self.assertRaisesRegex(ValueError, "not a fast-forward"):
            git.local("sync", start, write=True)
        self.assertEqual([cmd[0] for cmd in calls], ["fetch"])

    def test_sync_updates_only_scoped_origin_main_after_verified_fast_forward(self):
        git = object.__new__(RealDeliveryGit)
        git.target = lambda target: ("example/fake", target["remote"], "task/fake")
        git.tip = lambda *a: self.integration
        git.clean_branch = lambda: "refs/heads/main"
        git.ancestor = lambda *a: None
        ref = "refs/remotes/origin/main"
        start = {**self.delivery, "integration_commit": self.integration, "local_main": self.base,
                 "remote_main": self.integration}
        for remote in ("origin", "other"):
            with self.subTest(remote=remote):
                state = {"refs/heads/main": self.base, "FETCH_HEAD": self.integration, ref: self.base}
                calls = []

                def command(*args):
                    calls.append(args)
                    if args[0] == "for-each-ref":
                        return f"{ref}\t{state[ref]}\t"
                    if args[0] == "update-ref":
                        self.assertEqual(args, ("update-ref", "--no-deref", ref, self.integration, self.base))
                        self.assertEqual(state["refs/heads/main"], self.integration)
                        state[ref] = self.integration
                    if "merge" in args:
                        self.assertIn("--ff-only", args)
                        state["refs/heads/main"] = self.integration
                    return ""

                git.git = command
                git.oid = state.__getitem__
                data = {**start, "target": {**self.target, "remote": remote}}
                receipt = git.local("sync", data, write=True)
                self.assertEqual(git.local("sync", data), receipt)
                self.assertEqual(sum(args[0] == "update-ref" for args in calls), int(remote == "origin"))
                self.assertEqual(receipt.get("origin_main"), self.integration if remote == "origin" else None)
                if remote == "origin":
                    state[ref] = self.base
                    with self.assertRaisesRegex(ValueError, "origin/main does not match"):
                        git.local("sync", data)

    def test_already_committed_whole_branch_freeze_does_not_make_an_extra_commit(self):
        git = object.__new__(RealDeliveryGit)
        git.root = self.root
        git.environment = None
        git.deadline = float("inf")
        git.target = lambda target: ("example/fake", "origin", "task/fake")
        git.tip = lambda *a: self.base
        git.oid = lambda ref: self.head if ref == "HEAD" else self.base
        commands = []

        def command(*args):
            commands.append(args)
            if args[:2] == ("merge-base", "--all"):
                return self.base
            if args[0] == "rev-parse":
                return str(self.root / args[-1])
            return ""

        git.git = command
        patch_bytes = b"fixture: aggregate binary-capable patch across several commits"
        with patch("ai_agent_fabric.delivery_github._git", return_value=patch_bytes):
            self.actual_diff.return_value = hashlib.sha256(patch_bytes).hexdigest()
            frozen = git.freeze({**self.delivery, "task_id": self.task,
                                 "diff_sha256": self.actual_diff.return_value}, write=True)
        self.assertEqual(frozen["head"], self.head)
        self.assertEqual(frozen["merge_base"], self.base)
        self.assertFalse(any(cmd[0] in {"commit", "rev-list"} for cmd in commands))

    def test_driver_budget_is_durable_and_does_not_release_attempt(self):
        self.enable_pending()
        self.managed(patch("ai_agent_fabric.socrates._DRIVER_CALLS", 1))
        key = self.request("dev")
        start = self.data("implementation", {"target": self.target, "base": self.base, "clean": True,
                                             "from_synced_main": True, "request_id": key})
        issued = self.pending({"action": "start", "preflight": start})
        for _ in range(2):
            stopped = self.pending({"action": "next"})
            self.assertEqual(stopped["status"], "reconcile-only")
            self.assertEqual(stopped["attempt"], issued["attempt"])
            self.assertIn("budget exhausted", stopped["reason"])
        observed = self.snapshot()["tasks"][0]["delivery_observation"]
        self.assertEqual(observed["driver"]["calls"], 1)
        self.assertTrue(observed["driver"]["exhausted"])
        self.assertEqual(observed["driver"]["stop"], stopped)

    def test_actual_effect_fence_rejects_changed_cursor_after_consumption(self):
        self.reviewed()
        attempt = self.begin("publish", {**self.delivery, "safe_upstream": True})
        intent = memory.read_delivery_intent(self.root, self.task, "publish")
        self.submit(self.data("publish", {}, operation="report", status="blocked"), "report")
        with self.assertRaisesRegex(ValueError, "report cursor changed"):
            _send_remote(self.root, self.task, self.client, self.thread, intent, timeout=1)
        self.assertEqual(self.provider.sent, [])
        self.assertEqual(self.snapshot()["tasks"][0]["delivery_observation"]["unresolved_attempt"]["action_key"], attempt)
