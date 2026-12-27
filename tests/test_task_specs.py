from pathlib import Path
import json
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from ai_agent_fabric.task_specs import _git_task_metadata_evidence, apply_missing_task_metadata, approve_planned_task, approval_preview, attest_chat_approval, attest_root_delegation, attest_root_approval, delegation_preview, preview_missing_task_metadata, revoke_root_delegation, create_task, implementation_readiness, slugify, validate_task
from ai_agent_fabric.distribution import install_release, onboard_project


SOURCE_ROOT = Path(__file__).resolve().parents[1]


def bound_project(root: Path) -> Path:
    project = root / "project"
    project.mkdir()
    home = root / "fabric-home"
    install_release(SOURCE_ROOT, home, "test")
    onboard_project(project, "codex", home, "test")
    return project


class TaskSpecsTest(unittest.TestCase):
    def test_missing_metadata_preview_is_provenance_bound_and_apply_creates_only_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = bound_project(Path(directory))
            package = create_task(project, "Fix save error", "small-bug")
            (package / "task.json").unlink()
            owner_values = {
                "work_class": "small-bug",
                "tracker": {"provider": "none", "reference": None, "url": None},
                "workflow": {"schema_version": 1, "spec_revision": 1, "plan_revision": 1},
            }
            preview = preview_missing_task_metadata(project, "fix-save-error", owner_values=owner_values)
            self.assertTrue(preview["ready"])
            self.assertEqual(preview["proposed_metadata"]["title"], "Fix save error")
            self.assertTrue(any(source["kind"] == "task-document" for source in preview["sources"]))
            self.assertEqual(preview["unknown_fields"], [])
            result = apply_missing_task_metadata(
                project, "fix-save-error", preview["preview_sha256"], owner_values=owner_values,
            )
            self.assertTrue(result["created"])
            self.assertEqual(json.loads((package / "task.json").read_text(encoding="utf-8"))["title"], "Fix save error")

    def test_missing_metadata_conflict_blocks_owner_override_and_stale_preview(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = bound_project(Path(directory))
            package = create_task(project, "Fix save error", "small-bug")
            (package / "task.json").unlink()
            conflict = preview_missing_task_metadata(
                project, "fix-save-error", memory_evidence={"title": "Different title"},
                owner_values={"title": "Owner title"},
            )
            self.assertFalse(conflict["ready"])
            self.assertIn("title", conflict["conflict_fields"])
            stale = preview_missing_task_metadata(
                project, "fix-save-error", owner_values={
                    "work_class": "small-bug",
                    "tracker": {"provider": "none", "reference": None, "url": None},
                    "workflow": {"schema_version": 1, "spec_revision": 1, "plan_revision": 1},
                },
            )
            (package / "tasks.md").write_text("# Tasks — Changed title\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "evidence changed"):
                apply_missing_task_metadata(
                    project, "fix-save-error", stale["preview_sha256"], owner_values=stale["owner_values"],
                )
            self.assertFalse((package / "task.json").exists())

    def test_unreadable_present_source_blocks_recovery_and_missing_sources_are_reported(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = bound_project(Path(directory))
            package = create_task(project, "Fix save error", "small-bug")
            (package / "task.json").unlink()
            original_read_bytes = Path.read_bytes

            def read_with_document_denied(path: Path) -> bytes:
                if path == package / "tasks.md":
                    raise PermissionError("fixture unreadable source")
                return original_read_bytes(path)

            owner_values = {
                "title": "Fix save error",
                "work_class": "small-bug",
                "tracker": {"provider": "none", "reference": None, "url": None},
                "workflow": {"schema_version": 1, "spec_revision": 1, "plan_revision": 1},
            }
            with mock.patch.object(Path, "read_bytes", read_with_document_denied):
                preview = preview_missing_task_metadata(project, "fix-save-error", owner_values=owner_values)
            self.assertFalse(preview["inspection_complete"])
            self.assertFalse(preview["ready"])
            self.assertTrue(any(source["status"] == "unreadable" for source in preview["incomplete_sources"]))
            self.assertTrue(any(source["status"] == "missing" for source in preview["sources"]))

    def test_failed_exclusive_write_removes_partial_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = bound_project(Path(directory))
            package = create_task(project, "Fix save error", "small-bug")
            (package / "task.json").unlink()
            owner_values = {
                "work_class": "small-bug",
                "tracker": {"provider": "none", "reference": None, "url": None},
                "workflow": {"schema_version": 1, "spec_revision": 1, "plan_revision": 1},
            }
            preview = preview_missing_task_metadata(project, "fix-save-error", owner_values=owner_values)
            with mock.patch("ai_agent_fabric.task_specs.os.write", side_effect=OSError("injected write failure")):
                with self.assertRaisesRegex(ValueError, "partial output was removed"):
                    apply_missing_task_metadata(
                        project, "fix-save-error", preview["preview_sha256"], owner_values=owner_values,
                    )
            self.assertFalse((package / "task.json").exists())

    def test_tag_only_manifest_is_used_as_git_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            package = root / "docs/specs/active/task-id"
            package.mkdir(parents=True)
            metadata = {
                "schema_version": 1, "id": "task-id", "title": "Tagged task", "work_class": "planned",
                "status": "active", "tracker": {"provider": "none", "reference": None, "url": None},
                "workflow": {"schema_version": 1, "spec_revision": 2, "plan_revision": 3},
            }
            raw = json.dumps(metadata).encode("utf-8")

            def fake_git(arguments: list[str], **kwargs: object) -> SimpleNamespace:
                if "rev-parse" in arguments:
                    return SimpleNamespace(returncode=0, stdout=str(root) + "\n", stderr="")
                if "for-each-ref" in arguments:
                    self.assertIn("refs/tags", arguments)
                    return SimpleNamespace(returncode=0, stdout="refs/tags/task-v1\n", stderr="")
                if "log" in arguments:
                    if "refs/tags/task-v1" in arguments:
                        return SimpleNamespace(returncode=0, stdout="abc123\n", stderr="")
                    return SimpleNamespace(returncode=0, stdout="", stderr="")
                if "show" in arguments:
                    return SimpleNamespace(returncode=0, stdout=raw, stderr=b"")
                raise AssertionError(arguments)

            with mock.patch("ai_agent_fabric.task_specs.subprocess.run", side_effect=fake_git):
                sources, conflicts = _git_task_metadata_evidence(root, [("active", package)], "task-id")
            self.assertEqual(conflicts, [])
            self.assertTrue(any(source.get("reference") == "refs/tags/task-v1" and source.get("metadata") == metadata
                                for source in sources))

    def test_git_history_timeout_is_reported_as_incomplete(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            package = root / "docs/specs/active/task-id"
            package.mkdir(parents=True)

            def fake_git(arguments: list[str], **kwargs: object) -> SimpleNamespace:
                if "rev-parse" in arguments:
                    return SimpleNamespace(returncode=0, stdout=str(root) + "\n", stderr="")
                if "for-each-ref" in arguments:
                    return SimpleNamespace(returncode=0, stdout="refs/tags/task-v1\n", stderr="")
                raise subprocess.TimeoutExpired(arguments, 5)

            with mock.patch("ai_agent_fabric.task_specs.subprocess.run", side_effect=fake_git):
                sources, _ = _git_task_metadata_evidence(root, [("active", package)], "task-id")
            self.assertTrue(any(source.get("status") == "timeout" and source.get("inspection_complete") is False
                                for source in sources))

    def test_russian_title_uses_english_ascii_task_id_and_preserves_title(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = bound_project(Path(directory))
            title = "Проверить и упорядочить каталог компонентов"
            package = create_task(project, title, "small-bug")
            self.assertEqual(package.name, "review-and-organize-component-catalog")
            task = __import__("json").loads((package / "task.json").read_text(encoding="utf-8"))
            self.assertEqual(task["id"], "review-and-organize-component-catalog")
            self.assertEqual(task["title"], title)

    def test_english_title_has_predictable_kebab_slug(self) -> None:
        self.assertEqual(slugify("Fix save error"), "fix-save-error")

    def test_unicode_explicit_id_is_rejected_before_package_creation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = bound_project(Path(directory))
            with self.assertRaisesRegex(ValueError, "ASCII kebab-case"):
                create_task(project, "Русская задача", "small-bug", "русская-задача")
            self.assertFalse((project / "docs/specs/active").exists())
    def test_small_bug_has_only_lightweight_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = bound_project(Path(directory))
            package = create_task(project, "Fix save error", "small-bug")
            self.assertTrue((package / "tasks.md").is_file())
            self.assertFalse((package / "spec.md").exists())
            self.assertEqual(validate_task(project, "fix-save-error"), [])

    def test_planned_work_has_full_artifact_set(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = bound_project(Path(directory))
            package = create_task(project, "Add account export", "planned")
            for name in ("spec.md", "research.md", "plan.md", "kepler.md", "tasks.md", "session-state.md"):
                self.assertTrue((package / name).is_file())
            self.assertEqual(validate_task(project, "add-account-export"), [])

    def test_validator_detects_missing_planned_artifact(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = bound_project(Path(directory))
            package = create_task(project, "Add account export", "planned")
            (package / "kepler.md").unlink()
            self.assertIn("Missing required artifact: kepler.md", validate_task(project, "add-account-export"))

    def test_runtime_research_append_preserves_an_approved_planning_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = bound_project(Path(directory))
            package = create_task(project, "Add account export", "planned")
            kepler_path = package / "kepler.json"
            kepler = json.loads(kepler_path.read_text(encoding="utf-8"))
            kepler["verdict"] = "advice"
            kepler_path.write_text(json.dumps(kepler, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            preview = approval_preview(project, "add-account-export")
            digest = str(preview["kepler_verdict_sha256"])
            approve_planned_task(project, "add-account-export", f"approve add-account-export {digest}", digest)
            baseline = json.loads((package / "approval.json").read_text(encoding="utf-8"))["artifact_digests"]["research.md"]

            with (package / "research.md").open("a", encoding="utf-8") as handle:
                handle.write("\n## Runtime observation\n\n- Endpoint returned an unknown state.\n")

            self.assertTrue(implementation_readiness(project, "add-account-export")["ready"])
            self.assertEqual(approval_preview(project, "add-account-export")["artifact_digests"]["research.md"], baseline)

            research_path = package / "research.md"
            research_path.write_text(research_path.read_text(encoding="utf-8").replace("## Evidence", "## Changed evidence", 1), encoding="utf-8")
            reasons = implementation_readiness(project, "add-account-export")["reasons"]
            self.assertIn("Kepler verdict does not match the current spec, research, and plan content", reasons)

    def test_unrecognized_chat_approval_cannot_bypass_the_terminal_gate(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = bound_project(Path(directory))
            package = create_task(project, "Add account export", "planned")
            kepler_path = package / "kepler.json"
            kepler = json.loads(kepler_path.read_text(encoding="utf-8"))
            kepler["verdict"] = "advice"
            kepler_path.write_text(json.dumps(kepler), encoding="utf-8")
            preview = approval_preview(project, "add-account-export")
            digest = str(preview["kepler_verdict_sha256"])
            with self.assertRaisesRegex(ValueError, "not confirmed"):
                approve_planned_task(project, "add-account-export", "no", digest)
            with self.assertRaisesRegex(ValueError, "changed after preview"):
                approve_planned_task(project, "add-account-export", "yes", "0" * 64)
            approval_path = approve_planned_task(project, "add-account-export", "yes", digest)
            self.assertTrue(implementation_readiness(project, "add-account-export")["ready"])

            approval = json.loads(approval_path.read_text(encoding="utf-8"))
            approval["approval_method"] = "owner-chat"
            approval_path.write_text(json.dumps(approval), encoding="utf-8")
            result = implementation_readiness(project, "add-account-export")
            self.assertFalse(result["ready"])
            self.assertIn("Planned work requires explicit human approval or a valid delegated Root decision", result["reasons"])

    def test_root_decision_requires_current_task_bound_grant_and_revocation_invalidates_it(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = bound_project(Path(directory))
            package = create_task(project, "Add account export", "planned")
            kepler_path = package / "kepler.json"
            verdict = json.loads(kepler_path.read_text(encoding="utf-8"))
            verdict["verdict"] = "advice"
            kepler_path.write_text(json.dumps(verdict), encoding="utf-8")
            task = "add-account-export"
            grant = attest_root_delegation(project, task, "owner-chat", "root-chat")
            preview = approval_preview(project, task)
            with self.assertRaises(ValueError):
                attest_root_delegation(project, task, "owner-chat", "root-chat")
            with self.assertRaises(ValueError):
                attest_root_approval(project, task, preview["kepler_verdict_sha256"], grant["grant_id"], grant["grant_sha256"], "wrong-chat")
            approval = attest_root_approval(project, task, preview["kepler_verdict_sha256"], grant["grant_id"], grant["grant_sha256"], "root-chat")
            self.assertTrue(implementation_readiness(project, task)["ready"])
            self.assertEqual(json.loads(approval.read_text(encoding="utf-8"))["approved_by"], "root")
            with self.assertRaises(ValueError):
                revoke_root_delegation(project, task, "wrong-id", "owner-chat")
            revoke_root_delegation(project, task, grant["grant_id"], "owner-chat")
            self.assertFalse(implementation_readiness(project, task)["ready"])
            replacement = attest_root_delegation(project, task, "owner-chat", "root-chat")
            self.assertNotEqual(replacement["grant_id"], grant["grant_id"])
            self.assertFalse(implementation_readiness(project, task)["ready"])
            with self.assertRaises(ValueError):
                attest_root_approval(project, task, preview["kepler_verdict_sha256"], grant["grant_id"], grant["grant_sha256"], "root-chat")

    def test_root_grant_fails_closed_on_malformed_scope_time_and_changed_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = bound_project(Path(directory))
            package = create_task(project, "Add account export", "planned")
            kepler = package / "kepler.json"
            verdict = json.loads(kepler.read_text(encoding="utf-8"))
            verdict["verdict"] = "advice"
            kepler.write_text(json.dumps(verdict), encoding="utf-8")
            task = "add-account-export"
            grant = attest_root_delegation(project, task, "owner-chat", "root-chat")
            digest = approval_preview(project, task)["kepler_verdict_sha256"]
            attest_root_approval(project, task, digest, grant["grant_id"], grant["grant_sha256"], "root-chat")
            path = package / "delegation.json"
            original = json.loads(path.read_text(encoding="utf-8"))
            for key, value in (("task_id", "other-task"), ("granted_at", "2999-01-01T00:00:00Z"), ("expires_at", "2000-01-01T00:00:00Z"), ("status", "revoked")):
                altered = dict(original, **{key: value})
                path.write_text(json.dumps(altered), encoding="utf-8")
                self.assertFalse(implementation_readiness(project, task)["ready"], key)
            path.write_text('{"schema_version":1,"schema_version":1}', encoding="utf-8")
            self.assertEqual(delegation_preview(project, task)["state"], "invalid")
            self.assertFalse(implementation_readiness(project, task)["ready"])
            path.write_text(json.dumps(original, indent=2) + "\n", encoding="utf-8")
            (package / "plan.md").write_text("changed", encoding="utf-8")
            self.assertFalse(implementation_readiness(project, task)["ready"])

    def test_changed_kepler_verdict_invalidates_terminal_approval(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = bound_project(Path(directory))
            package = create_task(project, "Add account export", "planned")
            kepler_path = package / "kepler.json"
            kepler = json.loads(kepler_path.read_text(encoding="utf-8"))
            kepler["verdict"] = "advice"
            kepler_path.write_text(json.dumps(kepler), encoding="utf-8")
            digest = str(approval_preview(project, "add-account-export")["kepler_verdict_sha256"])
            approve_planned_task(project, "add-account-export", f"approve add-account-export {digest}", digest)
            self.assertTrue(implementation_readiness(project, "add-account-export")["ready"])

            kepler["out_of_scope_disposition"] = "backlog"
            kepler_path.write_text(json.dumps(kepler), encoding="utf-8")
            result = implementation_readiness(project, "add-account-export")
            self.assertFalse(result["ready"])
            self.assertIn("Approval does not match the current task artifacts and Kepler verdict", result["reasons"])

    def test_agent_attested_chat_is_task_bound_and_expires(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = bound_project(Path(directory))
            package = create_task(project, "Add account export", "planned")
            kepler_path = package / "kepler.json"
            kepler = json.loads(kepler_path.read_text(encoding="utf-8"))
            kepler["verdict"] = "advice"
            kepler_path.write_text(json.dumps(kepler), encoding="utf-8")
            digest = str(approval_preview(project, "add-account-export")["kepler_verdict_sha256"])
            with self.assertRaisesRegex(ValueError, "changed after preview"):
                attest_chat_approval(project, "add-account-export", "0" * 64, "chat:123")
            approval_path = attest_chat_approval(project, "add-account-export", digest, "chat:123")
            self.assertTrue(implementation_readiness(project, "add-account-export")["ready"])
            approval = json.loads(approval_path.read_text(encoding="utf-8"))
            self.assertEqual(approval["approval_method"], "agent-attested-chat")
            approval["task_id"] = "another-task"
            approval_path.write_text(json.dumps(approval), encoding="utf-8")
            self.assertFalse(implementation_readiness(project, "add-account-export")["ready"])
            approval["task_id"] = "add-account-export"
            approval["expires_at"] = "2000-01-01T00:00:00Z"
            approval_path.write_text(json.dumps(approval), encoding="utf-8")
            self.assertFalse(implementation_readiness(project, "add-account-export")["ready"])
            attest_chat_approval(project, "add-account-export", digest, "chat:123")
            with (package / "plan.md").open("a", encoding="utf-8") as handle:
                handle.write("Changed scope\n")
            self.assertFalse(implementation_readiness(project, "add-account-export")["ready"])

    def test_chat_approval_cli_records_decision_for_bound_project(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = bound_project(root)
            package = create_task(project, "Add account export", "planned")
            kepler_path = package / "kepler.json"
            kepler = json.loads(kepler_path.read_text(encoding="utf-8"))
            kepler["verdict"] = "advice"
            kepler_path.write_text(json.dumps(kepler), encoding="utf-8")
            digest = str(approval_preview(project, "add-account-export")["kepler_verdict_sha256"])
            result = subprocess.run(
                [sys.executable, str(SOURCE_ROOT / "scripts/run-fabric.py"), "spec", "attest-chat-approval",
                 str(project), "add-account-export", "--reviewed-kepler-sha256", digest,
                 "--chat-reference", "chat:123", "--home", str(root / "fabric-home")],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(implementation_readiness(project, "add-account-export")["ready"])
