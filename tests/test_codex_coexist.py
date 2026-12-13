import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from ai_agent_fabric import codex_project, project_install
from ai_agent_fabric.project_git_cleanup import project_git_cleanup_preview
from ai_agent_fabric.codex_coexist import recover, recovery_preview, uninstall, uninstall_preview

SOURCE = Path(__file__).resolve().parents[1]


class CoexistTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.project = Path(self.temporary.name).resolve() / "project"
        self.project.mkdir()
        preview = project_install.project_install_preview(self.project, SOURCE, "codex")
        project_install.install_project(self.project, SOURCE, "codex", expected_preview_sha256=preview["preview_sha256"])

    def test_existing_agents_are_backed_up_and_configuration_preserved(self):
        codex = self.project / ".codex"
        agents = codex / "agents"
        agents.mkdir(parents=True)
        (codex / "config.toml").write_bytes(b"configuration")
        (codex / "AGENTS.md").write_bytes(b"instructions")
        (agents / "socrates.toml").write_bytes(b"owner agent")
        (agents / "other.toml").write_bytes(b"other agent")
        (agents / "socrates.toml.user-backup.1").write_bytes(b"earlier backup")
        plan = codex_project.codex_project_preview(self.project)
        try:
            result = codex_project.install_codex_project(self.project, expected_preview_sha256=plan["preview_sha256"])
        except OSError as error:
            if "privilege" in str(error).lower():
                self.skipTest("native directory symlinks unavailable")
            raise
        self.assertEqual((agents / "socrates.toml.user-backup.1").read_bytes(), b"earlier backup")
        self.assertEqual((agents / "socrates.toml.user-backup.2").read_bytes(), b"owner agent")
        self.assertIn(".codex/agents/socrates.toml.user-backup.2", result["backups"])
        self.assertEqual((agents / "other.toml").read_bytes(), b"other agent")
        self.assertEqual((codex / "config.toml").read_bytes(), b"configuration")
        self.assertEqual((codex / "AGENTS.md").read_bytes(), b"instructions")
        receipt = json.loads((self.project / codex_project.RECEIPT).read_bytes())
        self.assertEqual(receipt["schema_version"], 2)
        self.assertEqual(codex_project.codex_project_status(self.project)["file_installation"], "installed")
        (agents / "socrates.toml").write_bytes(b"local edit")
        self.assertIn(".codex/agents/socrates.toml", codex_project.codex_project_status(self.project)["modified_files"])
        removal = uninstall_preview(self.project)
        result = uninstall(self.project, expected_preview_sha256=removal["preview_sha256"])
        self.assertEqual(result["file_installation"], "absent")
        self.assertFalse((agents / "socrates.toml").exists())
        self.assertEqual((agents / "socrates.toml.user-backup.3").read_bytes(), b"local edit")
        self.assertEqual((agents / "socrates.toml.user-backup.2").read_bytes(), b"owner agent")
        self.assertEqual((agents / "other.toml").read_bytes(), b"other agent")
        self.assertEqual((codex / "config.toml").read_bytes(), b"configuration")
        self.assertEqual((codex / "AGENTS.md").read_bytes(), b"instructions")

    def test_legacy_v2_uninstall_recovery_preserves_user_files(self):
        plan = codex_project.codex_project_preview(self.project)
        codex_project.install_codex_project(self.project, expected_preview_sha256=plan["preview_sha256"])
        receipt = self.project / codex_project.RECEIPT
        record = json.loads(receipt.read_bytes())
        record["files"] = [item for item in record["files"] if not item["path"].endswith("daedalus.toml")]
        receipt.write_bytes(project_install._json_bytes(record))
        agents = self.project / ".codex/agents"
        (agents / "daedalus.toml").write_bytes(b"unmanaged owner agent")
        (agents / "socrates.toml").write_bytes(b"modified owner agent")
        preview = uninstall_preview(self.project)
        self.assertEqual(len(preview["files"]), 8)
        from ai_agent_fabric.codex_journal import Journal
        original = Journal.perform
        def interrupt(journal, action, target, operation):
            if action == "remove-link":
                raise OSError("interrupted removal")
            return original(journal, action, target, operation)
        with mock.patch.object(Journal, "perform", interrupt):
            with self.assertRaisesRegex(OSError, "interrupted removal"):
                uninstall(self.project, expected_preview_sha256=preview["preview_sha256"])
        pending = recovery_preview(self.project)
        recover(self.project, expected_preview_sha256=pending["preview_sha256"])
        self.assertEqual((agents / "daedalus.toml").read_bytes(), b"unmanaged owner agent")
        self.assertEqual((agents / "socrates.toml.user-backup.1").read_bytes(), b"modified owner agent")
        self.assertFalse((agents / "socrates.toml").exists())
    def test_preview_rejects_stale_user_file(self):
        path = self.project / ".codex/agents/socrates.toml"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"before")
        plan = codex_project.codex_project_preview(self.project)
        path.write_bytes(b"after")
        with self.assertRaises(ValueError):
            codex_project.install_codex_project(self.project, expected_preview_sha256=plan["preview_sha256"])
        self.assertEqual(path.read_bytes(), b"after")
        self.assertFalse(os.path.lexists(self.project / codex_project.PENDING))

    def test_git_tracked_conflict_backup_stays_visible(self):
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        agents = self.project / ".codex/agents"
        agents.mkdir(parents=True)
        (agents / "socrates.toml").write_bytes(b"tracked owner agent")
        (agents / "other.toml").write_bytes(b"other")
        subprocess.run(["git", "-C", str(self.project), "add", ".codex/agents/socrates.toml"], check=True)
        plan = codex_project.codex_project_preview(self.project)
        try:
            codex_project.install_codex_project(self.project, expected_preview_sha256=plan["preview_sha256"])
        except OSError as error:
            if "privilege" in str(error).lower():
                self.skipTest("native directory symlinks unavailable")
            raise
        for name in ("socrates.toml.user-backup.1", "other.toml"):
            result = subprocess.run(["git", "-C", str(self.project), "check-ignore", "-q", "--no-index", f".codex/agents/{name}"])
            self.assertEqual(result.returncode, 1, name)
        status = subprocess.run(["git", "-C", str(self.project), "status", "--porcelain", "--untracked-files=all"], capture_output=True, text=True, check=True).stdout
        self.assertIn("socrates.toml.user-backup.1", status)
        self.assertIn("other.toml", status)
        cleanup = project_git_cleanup_preview(self.project)
        self.assertNotIn(".codex/agents", cleanup["git"]["paths"])
        self.assertNotIn(".codex/agents/socrates.toml", cleanup["git"]["paths"])

    def test_interrupted_install_resumes_only_with_matching_journal(self):
        plan = codex_project.codex_project_preview(self.project)
        real_symlink = os.symlink
        count = 0
        def fail_second(*args, **kwargs):
            nonlocal count
            count += 1
            if count == 2:
                raise PermissionError("injected failure")
            return real_symlink(*args, **kwargs)
        with mock.patch("ai_agent_fabric.codex_coexist.os.symlink", side_effect=fail_second):
            with self.assertRaisesRegex(OSError, "injected failure"):
                codex_project.install_codex_project(self.project, expected_preview_sha256=plan["preview_sha256"])
        self.assertEqual(codex_project.codex_project_status(self.project)["file_installation"], "incomplete")
        preview = recovery_preview(self.project)
        result = recover(self.project, expected_preview_sha256=preview["preview_sha256"])
        self.assertEqual(result["file_installation"], "installed")
        self.assertEqual(codex_project.codex_project_status(self.project)["file_installation"], "installed")

    def test_interrupted_uninstall_resumes_and_preserves_backup(self):
        plan = codex_project.codex_project_preview(self.project)
        codex_project.install_codex_project(self.project, expected_preview_sha256=plan["preview_sha256"])
        agent = self.project / ".codex/agents/socrates.toml"
        agent.write_bytes(b"local edit")
        removal = uninstall_preview(self.project)
        real_observe = codex_project._observe_link
        count = 0
        def fail_second(*args, **kwargs):
            nonlocal count
            count += 1
            if count == 2:
                raise PermissionError("injected failure")
            return real_observe(*args, **kwargs)
        with mock.patch("ai_agent_fabric.codex_coexist._observe_link", side_effect=fail_second):
            with self.assertRaisesRegex(OSError, "injected failure"):
                uninstall(self.project, expected_preview_sha256=removal["preview_sha256"])
        preview = recovery_preview(self.project)
        result = recover(self.project, expected_preview_sha256=preview["preview_sha256"])
        self.assertEqual(result["file_installation"], "absent")
        self.assertEqual(agent.with_name(agent.name + ".user-backup.1").read_bytes(), b"local edit")

    def test_recovery_stops_if_completed_path_is_replaced(self):
        plan = codex_project.codex_project_preview(self.project)
        with mock.patch("ai_agent_fabric.codex_coexist.os.symlink", side_effect=PermissionError("injected")):
            with self.assertRaises(OSError):
                codex_project.install_codex_project(self.project, expected_preview_sha256=plan["preview_sha256"])
        agents = self.project / ".codex/agents"
        agents.rmdir()
        agents.mkdir()
        preview = recovery_preview(self.project)
        with self.assertRaisesRegex(OSError, "Completed transaction path changed"):
            recover(self.project, expected_preview_sha256=preview["preview_sha256"])

    def test_recovery_after_pending_removed_before_event_cleanup(self):
        plan = codex_project.codex_project_preview(self.project)
        with mock.patch("ai_agent_fabric.codex_journal.Journal.cleanup", side_effect=OSError("cleanup interrupted")):
            with self.assertRaisesRegex(OSError, "cleanup interrupted"):
                codex_project.install_codex_project(self.project, expected_preview_sha256=plan["preview_sha256"])
        self.assertFalse((self.project / codex_project.PENDING).exists())
        self.assertEqual(codex_project.codex_project_status(self.project)["file_installation"], "incomplete")
        preview = recovery_preview(self.project)
        result = recover(self.project, expected_preview_sha256=preview["preview_sha256"])
        self.assertEqual(result["file_installation"], "installed")
        self.assertEqual(codex_project.codex_project_status(self.project)["file_installation"], "installed")

    def test_recovery_before_event_journal_creation(self):
        plan = codex_project.codex_project_preview(self.project)
        with mock.patch("ai_agent_fabric.codex_coexist.Journal", side_effect=OSError("journal unavailable")):
            with self.assertRaisesRegex(OSError, "journal unavailable"):
                codex_project.install_codex_project(self.project, expected_preview_sha256=plan["preview_sha256"])
        preview = recovery_preview(self.project)
        self.assertFalse(preview["events_present"])
        self.assertEqual(recover(self.project, expected_preview_sha256=preview["preview_sha256"])["file_installation"], "installed")

    def test_replace_failure_reuses_verified_staging_file(self):
        agent = self.project / ".codex/agents/socrates.toml"
        agent.parent.mkdir(parents=True)
        agent.write_bytes(b"owner agent")
        plan = codex_project.codex_project_preview(self.project)
        real_replace = os.replace
        def fail_agent(source, destination):
            if Path(destination) == agent:
                raise PermissionError("replace denied")
            return real_replace(source, destination)
        with mock.patch("ai_agent_fabric.codex_files.os.replace", side_effect=fail_agent):
            with self.assertRaisesRegex(OSError, "replace denied"):
                codex_project.install_codex_project(self.project, expected_preview_sha256=plan["preview_sha256"])
        temporary = agent.with_name(agent.name + ".fabric-new")
        self.assertTrue(temporary.exists())
        preview = recovery_preview(self.project)
        recover(self.project, expected_preview_sha256=preview["preview_sha256"])
        self.assertFalse(temporary.exists())
        self.assertEqual(agent.with_name(agent.name + ".user-backup.1").read_bytes(), b"owner agent")
        self.assertEqual(codex_project.codex_project_status(self.project)["file_installation"], "installed")

    def test_git_failure_keeps_transaction_and_detects_changed_excludes(self):
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        plan = codex_project.codex_project_preview(self.project)
        with mock.patch("ai_agent_fabric.codex_coexist.apply_project_git_plan", side_effect=OSError("git failed")):
            with self.assertRaisesRegex(OSError, "git failed"):
                codex_project.install_codex_project(self.project, expected_preview_sha256=plan["preview_sha256"])
        self.assertEqual(codex_project.codex_project_status(self.project)["file_installation"], "incomplete")
        exclude = Path(plan["git"]["exclude"])
        original = exclude.read_bytes()
        preview = recovery_preview(self.project)
        exclude.write_bytes(original + b"\n# external edit\n")
        with self.assertRaisesRegex(OSError, "Ambiguous interrupted transaction step"):
            recover(self.project, expected_preview_sha256=preview["preview_sha256"])
        exclude.write_bytes(original)
        preview = recovery_preview(self.project)
        self.assertEqual(recover(self.project, expected_preview_sha256=preview["preview_sha256"])["file_installation"], "installed")

    def test_recovery_refuses_changed_staging_file(self):
        agent = self.project / ".codex/agents/socrates.toml"
        agent.parent.mkdir(parents=True)
        agent.write_bytes(b"owner agent")
        plan = codex_project.codex_project_preview(self.project)
        real_replace = os.replace
        def fail_agent(source, destination):
            if Path(destination) == agent:
                raise PermissionError("replace denied")
            return real_replace(source, destination)
        with mock.patch("ai_agent_fabric.codex_files.os.replace", side_effect=fail_agent):
            with self.assertRaises(OSError):
                codex_project.install_codex_project(self.project, expected_preview_sha256=plan["preview_sha256"])
        temporary = agent.with_name(agent.name + ".fabric-new")
        temporary.write_bytes(b"foreign modification")
        preview = recovery_preview(self.project)
        with self.assertRaisesRegex(OSError, "Completed transaction path changed"):
            recover(self.project, expected_preview_sha256=preview["preview_sha256"])
        self.assertEqual(temporary.read_bytes(), b"foreign modification")
        self.assertEqual(agent.read_bytes(), b"owner agent")

    def test_uninstall_remove_failure_resumes_without_overwriting_backup(self):
        plan = codex_project.codex_project_preview(self.project)
        codex_project.install_codex_project(self.project, expected_preview_sha256=plan["preview_sha256"])
        agent = self.project / ".codex/agents/socrates.toml"
        agent.write_bytes(b"local modification")
        removal = uninstall_preview(self.project)
        real_unlink = Path.unlink
        def fail_agent(path, *args, **kwargs):
            if path == agent:
                raise PermissionError("remove denied")
            return real_unlink(path, *args, **kwargs)
        with mock.patch.object(Path, "unlink", fail_agent):
            with self.assertRaisesRegex(OSError, "remove denied"):
                uninstall(self.project, expected_preview_sha256=removal["preview_sha256"])
        backup = agent.with_name(agent.name + ".user-backup.1")
        self.assertEqual(backup.read_bytes(), b"local modification")
        preview = recovery_preview(self.project)
        self.assertEqual(recover(self.project, expected_preview_sha256=preview["preview_sha256"])["file_installation"], "absent")
        self.assertEqual(backup.read_bytes(), b"local modification")

    def test_install_preview_rejects_exact_hidden_backup_name(self):
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        agent = self.project / ".codex/agents/socrates.toml"
        agent.parent.mkdir(parents=True)
        agent.write_bytes(b"owner")
        for number in (1, 2):
            agent.with_name(agent.name + f".user-backup.{number}").write_bytes(b"earlier")
        (self.project / ".gitignore").write_text("*.user-*.3\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Git hides"):
            codex_project.codex_project_preview(self.project)
        self.assertEqual(agent.read_bytes(), b"owner")
        self.assertFalse(agent.with_name(agent.name + ".user-backup.3").exists())

    def test_uninstall_and_recovery_refuse_new_rule_hiding_backup(self):
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        plan = codex_project.codex_project_preview(self.project)
        codex_project.install_codex_project(self.project, expected_preview_sha256=plan["preview_sha256"])
        agent = self.project / ".codex/agents/socrates.toml"
        agent.write_bytes(b"local change")
        for number in (1, 2):
            agent.with_name(agent.name + f".user-backup.{number}").write_bytes(b"earlier")
        ignore = self.project / ".gitignore"
        ignore.write_text("*.user-*.3\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Git hides"):
            uninstall_preview(self.project)
        ignore.unlink()
        removal = uninstall_preview(self.project)
        with mock.patch("ai_agent_fabric.codex_coexist.backup_file", side_effect=PermissionError("interrupted")):
            with self.assertRaises(OSError):
                uninstall(self.project, expected_preview_sha256=removal["preview_sha256"])
        ignore.write_text("*.user-*.3\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Git hides"):
            recovery_preview(self.project)
        self.assertEqual(agent.read_bytes(), b"local change")
        self.assertFalse(agent.with_name(agent.name + ".user-backup.3").exists())
        ignore.unlink()
        preview = recovery_preview(self.project)
        self.assertEqual(recover(self.project, expected_preview_sha256=preview["preview_sha256"])["file_installation"], "absent")
        self.assertEqual(agent.with_name(agent.name + ".user-backup.3").read_bytes(), b"local change")
