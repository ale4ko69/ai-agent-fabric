"""Focused update transition checks for user-owned agent files."""
from pathlib import Path
import os
import tempfile
import unittest
from ai_agent_fabric import project_update


class AgentRecordTransitions(unittest.TestCase):
    def test_missing_agent_is_restored_and_rollback_restores_absence(self):
        with tempfile.TemporaryDirectory() as root:
            project = Path(root)
            (project / ".codex/agents").mkdir(parents=True)
            name = ".codex/agents/socrates.toml"
            project_update._switch_record(project, name, None, b"fabric")
            self.assertEqual((project / name).read_bytes(), b"fabric")
            project_update._switch_record(project, name, b"fabric", None)
            self.assertFalse((project / name).exists())

    def test_interrupted_hardlink_publication_recovers(self):
        with tempfile.TemporaryDirectory() as root:
            project = Path(root)
            (project / ".codex/agents").mkdir(parents=True)
            name = ".codex/agents/socrates.toml"
            temp = project / (name + ".fabric-update.tmp")
            temp.write_bytes(b"fabric")
            os.link(temp, project / name)
            project_update._switch_record(project, name, None, b"fabric")
            self.assertEqual((project / name).read_bytes(), b"fabric")
            self.assertFalse(temp.exists())

    def test_changed_agent_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as root:
            project = Path(root)
            (project / ".codex/agents").mkdir(parents=True)
            name = ".codex/agents/socrates.toml"
            (project / name).write_bytes(b"owner edit")
            with self.assertRaises(ValueError):
                project_update._switch_record(project, name, b"old", b"new")
            self.assertEqual((project / name).read_bytes(), b"owner edit")


class AdapterUpdateIntegration(unittest.TestCase):
    def test_update_refuses_modified_agent_then_restores_missing_agent(self):
        from unittest import mock
        from ai_agent_fabric import codex_project, distribution, project_install, project_update
        source = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as root:
            project = Path(root).resolve() / "project"
            project.mkdir()
            with mock.patch.object(distribution, "_source_version", return_value="0.1.31"):
                preview = project_install.project_install_preview(project, source, "codex")
                project_install.install_project(project, source, "codex", expected_preview_sha256=preview["preview_sha256"])
            try:
                preview = codex_project.codex_project_preview(project)
                codex_project.install_codex_project(project, expected_preview_sha256=preview["preview_sha256"])
            except OSError as error:
                if os.name == "nt" and getattr(error, "winerror", None) in (5, 1314):
                    self.skipTest("Native symlink privilege unavailable")
                raise
            target = project / ".codex/agents/socrates.toml"
            original = target.read_bytes()
            target.write_bytes(b"local change")
            missing = project / ".codex/agents/plato.toml"
            missing.unlink()
            with self.assertRaisesRegex(ValueError, r"Managed Codex.*socrates\.toml.*back up.*replaces"):
                project_update.project_update_preview(project, source)
            self.assertEqual(target.read_bytes(), b"local change")
            self.assertFalse(missing.exists())
            backup = project / "socrates-owner-backup.toml"
            backup.write_bytes(target.read_bytes())
            target.write_bytes(original)
            with mock.patch("ai_agent_fabric.project_processes.active_project_processes", return_value=[]):
                preview = project_update.project_update_preview(project, source)
                project_update.update_project_only(project, source, expected_preview_sha256=preview["preview_sha256"], offline_confirmed=True)
            self.assertEqual(backup.read_bytes(), b"local change")
            self.assertEqual(target.read_bytes(), original)
            self.assertTrue(missing.is_file())
            self.assertEqual(codex_project.codex_project_status(project)["file_installation"], "installed")

    def test_rollback_removes_agent_created_for_a_missing_file(self):
        from unittest import mock
        from ai_agent_fabric import codex_project, distribution, project_install, project_update
        source = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as root:
            project = Path(root).resolve() / "project"
            project.mkdir()
            with mock.patch.object(distribution, "_source_version", return_value="0.1.31"):
                preview = project_install.project_install_preview(project, source, "codex")
                project_install.install_project(project, source, "codex", expected_preview_sha256=preview["preview_sha256"])
            try:
                preview = codex_project.codex_project_preview(project)
                codex_project.install_codex_project(project, expected_preview_sha256=preview["preview_sha256"])
            except OSError as error:
                if os.name == "nt" and getattr(error, "winerror", None) in (5, 1314):
                    self.skipTest("Native symlink privilege unavailable")
                raise
            target = project / ".codex/agents/socrates.toml"
            original = target.read_bytes()
            missing = project / ".codex/agents/plato.toml"
            missing.unlink()
            real_switch = project_update._switch_record
            def interrupt(project_root, name, old, new):
                real_switch(project_root, name, old, new)
                if name.endswith("socrates.toml"):
                    raise OSError("injected interruption")
            with mock.patch("ai_agent_fabric.project_processes.active_project_processes", return_value=[]):
                preview = project_update.project_update_preview(project, source)
                with mock.patch.object(project_update, "_switch_record", side_effect=interrupt):
                    with self.assertRaisesRegex(OSError, "injected interruption"):
                        project_update.update_project_only(project, source, expected_preview_sha256=preview["preview_sha256"], offline_confirmed=True)
                pending = project_update.project_recovery_preview(project, source)
                project_update.rollback_project_only(project, source, expected_preview_sha256=pending["preview_sha256"], offline_confirmed=True)
            self.assertEqual(target.read_bytes(), original)
            self.assertFalse(missing.exists())

    def test_legacy_link_migration_preserves_neighbor_config(self):
        from unittest import mock
        from ai_agent_fabric import codex_project, project_install, project_update
        source = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as root:
            project = Path(root).resolve() / "project"
            project.mkdir()
            preview = project_install.project_install_preview(project, source, "codex")
            project_install.install_project(project, source, "codex", expected_preview_sha256=preview["preview_sha256"])
            try:
                preview = codex_project._plan(project)
                codex_project._legacy_install_codex_project(project, expected_preview_sha256=preview["preview_sha256"])
            except OSError as error:
                if os.name == "nt" and getattr(error, "winerror", None) in (5, 1314):
                    self.skipTest("Native symlink privilege unavailable")
                raise
            config = project / ".codex/config.toml"
            config.write_bytes(b"user configuration")
            import json, subprocess, sys
            runner = [sys.executable, "-I", "-S", "-B", str(source / "scripts/run-fabric.py"), "project", "codex-migrate", str(project)]
            result = subprocess.run([*runner, "--preview", "--json"], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            digest = json.loads(result.stdout)["preview_sha256"]
            subprocess.run([*runner, "--apply", "--expected-preview-sha256", digest, "--offline-confirmed", "--json"], capture_output=True, text=True, check=True)
            self.assertEqual(config.read_bytes(), b"user configuration")
            self.assertFalse((project / ".codex/agents").is_symlink())
            self.assertEqual(codex_project.codex_project_status(project)["file_installation"], "installed")

    def test_interrupted_legacy_migration_resumes(self):
        from unittest import mock
        from ai_agent_fabric import codex_files, codex_project, project_install, project_update
        source = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as root:
            project = Path(root).resolve() / "project"
            project.mkdir()
            preview = project_install.project_install_preview(project, source, "codex")
            project_install.install_project(project, source, "codex", expected_preview_sha256=preview["preview_sha256"])
            preview = codex_project._plan(project)
            codex_project._legacy_install_codex_project(project, expected_preview_sha256=preview["preview_sha256"])
            original = codex_files.publish_file
            calls = 0
            def interrupted(path, expected, data, **kwargs):
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise OSError("injected migration interruption")
                return original(path, expected, data, **kwargs)
            with mock.patch("ai_agent_fabric.project_processes.active_project_processes", return_value=[]):
                preview = project_update.project_codex_migration_preview(project)
                with mock.patch.object(codex_files, "publish_file", side_effect=interrupted):
                    with self.assertRaisesRegex(OSError, "injected migration interruption"):
                        project_update.migrate_project_codex(project, expected_preview_sha256=preview["preview_sha256"], offline_confirmed=True)
                recovery = project_update.project_codex_migration_recovery_preview(project)
                result = project_update.project_codex_migration_recover(project, expected_preview_sha256=recovery["preview_sha256"], offline_confirmed=True)
            self.assertEqual(result["status"], "migrated")
            self.assertEqual(codex_project.codex_project_status(project)["file_installation"], "installed")

    def test_legacy_git_exclusion_requires_owner_reconciliation(self):
        import subprocess
        from unittest import mock
        from ai_agent_fabric import codex_project, project_install, project_update
        source = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as root:
            project = Path(root).resolve() / "project"
            project.mkdir()
            subprocess.run(["git", "init", "-q", str(project)], check=True)
            preview = project_install.project_install_preview(project, source, "codex")
            project_install.install_project(project, source, "codex", expected_preview_sha256=preview["preview_sha256"])
            preview = codex_project._plan(project)
            codex_project._legacy_install_codex_project(project, expected_preview_sha256=preview["preview_sha256"])
            exclude = project / ".git/info/exclude"
            before = exclude.read_bytes()
            with self.assertRaisesRegex(ValueError, "owner reconciliation"):
                project_update.project_codex_migration_preview(project)
            self.assertEqual(exclude.read_bytes(), before)
            self.assertTrue((project / ".codex/agents").is_symlink())

    def test_user_rule_under_fabric_marker_is_never_claimed(self):
        from ai_agent_fabric import project_update
        rules = b"# AI Agent Fabric project installation\n/.agent-fabric/codex-project-installation.json\n/.codex/agents\n"
        with self.assertRaisesRegex(ValueError, "no proven ownership"):
            project_update._legacy_exclude_replacement(rules)

    def test_interrupted_legacy_migration_rolls_back(self):
        from unittest import mock
        from ai_agent_fabric import codex_files, codex_project, project_install, project_update
        source = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as root:
            project = Path(root).resolve() / "project"
            project.mkdir()
            preview = project_install.project_install_preview(project, source, "codex")
            project_install.install_project(project, source, "codex", expected_preview_sha256=preview["preview_sha256"])
            preview = codex_project._plan(project)
            codex_project._legacy_install_codex_project(project, expected_preview_sha256=preview["preview_sha256"])
            (project / ".codex/config.toml").write_bytes(b"user")
            original = codex_files.publish_file
            calls = 0
            def interrupted(path, expected, data, **kwargs):
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise OSError("injected migration interruption")
                return original(path, expected, data, **kwargs)
            with mock.patch("ai_agent_fabric.project_processes.active_project_processes", return_value=[]):
                preview = project_update.project_codex_migration_preview(project)
                with mock.patch.object(codex_files, "publish_file", side_effect=interrupted):
                    with self.assertRaisesRegex(OSError, "injected migration interruption"):
                        project_update.migrate_project_codex(project, expected_preview_sha256=preview["preview_sha256"], offline_confirmed=True)
                edited = next((project / ".codex/agents").glob("*.toml"))
                edited.write_bytes(b"user edits during migration")
                pending = project_update.project_codex_migration_recovery_preview(project)
                result = project_update.rollback_project_codex_migration(project, expected_preview_sha256=pending["preview_sha256"], offline_confirmed=True)
            self.assertEqual(result["status"], "rolled-back")
            self.assertTrue((project / ".codex/agents").is_symlink())
            self.assertEqual((project / ".codex/config.toml").read_bytes(), b"user")
            self.assertEqual(len(result["backups"]), 1)
            self.assertEqual((project / result["backups"][0]).read_bytes(), b"user edits during migration")
            self.assertEqual(codex_project.codex_project_status(project)["file_installation"], "installed")

    def test_migration_recovers_after_link_failure(self):
        from unittest import mock
        from ai_agent_fabric import codex_project, project_install, project_update
        source = Path(__file__).resolve().parents[1]
        for rollback in (False, True):
            with self.subTest(rollback=rollback), tempfile.TemporaryDirectory() as root:
                project = Path(root).resolve() / "project"
                project.mkdir()
                preview = project_install.project_install_preview(project, source, "codex")
                project_install.install_project(project, source, "codex", expected_preview_sha256=preview["preview_sha256"])
                preview = codex_project._plan(project)
                codex_project._legacy_install_codex_project(project, expected_preview_sha256=preview["preview_sha256"])
                with mock.patch("ai_agent_fabric.project_processes.active_project_processes", return_value=[]):
                    preview = project_update.project_codex_migration_preview(project)
                    with mock.patch("ai_agent_fabric.codex_files.os.link", side_effect=OSError("link fault")):
                        with self.assertRaisesRegex(OSError, "link fault"):
                            project_update.migrate_project_codex(project, expected_preview_sha256=preview["preview_sha256"], offline_confirmed=True)
                    recovery = project_update.project_codex_migration_recovery_preview(project)
                    function = project_update.rollback_project_codex_migration if rollback else project_update.project_codex_migration_recover
                    result = function(project, expected_preview_sha256=recovery["preview_sha256"], offline_confirmed=True)
                self.assertEqual(result["status"], "rolled-back" if rollback else "migrated")
                self.assertEqual(codex_project.codex_project_status(project)["file_installation"], "installed")

    def test_nested_user_ignore_prevents_legacy_migration(self):
        import subprocess
        from ai_agent_fabric import codex_project, project_install, project_update
        source = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as root:
            project = Path(root).resolve() / "project"
            project.mkdir()
            subprocess.run(["git", "init", "-q", str(project)], check=True)
            preview = project_install.project_install_preview(project, source, "codex")
            project_install.install_project(project, source, "codex", expected_preview_sha256=preview["preview_sha256"])
            preview = codex_project._plan(project)
            codex_project._legacy_install_codex_project(project, expected_preview_sha256=preview["preview_sha256"])
            exclude = project / ".git/info/exclude"
            exclude.write_bytes(exclude.read_bytes().replace(b"/.codex/agents\n", b""))
            ignore = project / ".gitignore"
            ignore.write_bytes(b"/.codex/agents/*\n")
            before = exclude.read_bytes()
            with self.assertRaisesRegex(ValueError, "owner reconciliation"):
                project_update.project_codex_migration_preview(project)
            self.assertEqual(ignore.read_bytes(), b"/.codex/agents/*\n")
            self.assertEqual(exclude.read_bytes(), before)
            self.assertTrue((project / ".codex/agents").is_symlink())

    def test_migration_refuses_substituted_stage_even_with_same_bytes(self):
        from unittest import mock
        from ai_agent_fabric import codex_project, project_install, project_update
        source = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as root:
            project = Path(root).resolve() / "project"
            project.mkdir()
            preview = project_install.project_install_preview(project, source, "codex")
            project_install.install_project(project, source, "codex", expected_preview_sha256=preview["preview_sha256"])
            preview = codex_project._plan(project)
            codex_project._legacy_install_codex_project(project, expected_preview_sha256=preview["preview_sha256"])
            with mock.patch("ai_agent_fabric.project_processes.active_project_processes", return_value=[]):
                preview = project_update.project_codex_migration_preview(project)
                with mock.patch("ai_agent_fabric.codex_files.os.link", side_effect=OSError("link fault")):
                    with self.assertRaises(OSError):
                        project_update.migrate_project_codex(project, expected_preview_sha256=preview["preview_sha256"], offline_confirmed=True)
                staged = next((project / ".codex/agents").glob("*.fabric-new"))
                data = staged.read_bytes()
                replacement = staged.with_name(staged.name + ".foreign")
                replacement.write_bytes(data)
                os.replace(replacement, staged)
                pending = project_update.project_codex_migration_recovery_preview(project)
                with self.assertRaises(ValueError):
                    project_update.project_codex_migration_recover(project, expected_preview_sha256=pending["preview_sha256"], offline_confirmed=True)
                self.assertEqual(staged.read_bytes(), data)

    def test_agent_update_staging_recovery_and_substitution(self):
        from unittest import mock
        from ai_agent_fabric import codex_project, distribution, project_install, project_update
        source = Path(__file__).resolve().parents[1]
        for substitute in (False, True):
            with self.subTest(substitute=substitute), tempfile.TemporaryDirectory() as root:
                project = Path(root).resolve() / "project"
                project.mkdir()
                with mock.patch.object(distribution, "_source_version", return_value="0.1.31"):
                    preview = project_install.project_install_preview(project, source, "codex")
                    project_install.install_project(project, source, "codex", expected_preview_sha256=preview["preview_sha256"])
                preview = codex_project.codex_project_preview(project)
                codex_project.install_codex_project(project, expected_preview_sha256=preview["preview_sha256"])
                render = codex_project.render_project_agents
                def new_agents(*args):
                    return {name: content + b"\n# New release\n" for name, content in render(*args).items()}
                real_replace = os.replace
                def fail_agent(src, dst):
                    if str(dst).endswith(".toml") and ".codex" in str(dst):
                        raise OSError("agent replace fault")
                    return real_replace(src, dst)
                with (mock.patch("ai_agent_fabric.project_processes.active_project_processes", return_value=[]),
                      mock.patch.object(codex_project, "render_project_agents", side_effect=new_agents)):
                    preview = project_update.project_update_preview(project, source)
                    with mock.patch.object(project_update.os, "replace", side_effect=fail_agent):
                        with self.assertRaisesRegex(OSError, "agent replace fault"):
                            project_update.update_project_only(project, source, expected_preview_sha256=preview["preview_sha256"], offline_confirmed=True)
                    staged = next((project / ".codex/agents").glob("*.fabric-update.tmp"))
                    if substitute:
                        data = staged.read_bytes()
                        other = staged.with_name(staged.name + ".foreign")
                        other.write_bytes(data)
                        real_replace(other, staged)
                    recovery = project_update.project_recovery_preview(project, source)
                    if substitute:
                        with self.assertRaises(ValueError):
                            project_update.repair_project_only(project, source, expected_preview_sha256=recovery["preview_sha256"], offline_confirmed=True)
                        self.assertTrue(staged.exists())
                    else:
                        result = project_update.repair_project_only(project, source, expected_preview_sha256=recovery["preview_sha256"], offline_confirmed=True)
                        self.assertEqual(result["status"], "repaired")

    def test_numeric_backup_wildcard_stops_legacy_migration(self):
        import subprocess
        from ai_agent_fabric import codex_project, project_install, project_update
        source = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as root:
            project = Path(root).resolve() / "project"
            project.mkdir()
            subprocess.run(["git", "init", "-q", str(project)], check=True)
            preview = project_install.project_install_preview(project, source, "codex")
            project_install.install_project(project, source, "codex", expected_preview_sha256=preview["preview_sha256"])
            preview = codex_project._plan(project)
            codex_project._legacy_install_codex_project(project, expected_preview_sha256=preview["preview_sha256"])
            exclude = project / ".git/info/exclude"
            exclude.write_bytes(exclude.read_bytes().replace(b"/.codex/agents\n", b""))
            ignore = project / ".gitignore"
            rule = b"*.user-backup.[0-9]*\n"
            ignore.write_bytes(rule)
            before = exclude.read_bytes()
            with self.assertRaisesRegex(ValueError, "owner reconciliation"):
                project_update.project_codex_migration_preview(project)
            self.assertEqual(ignore.read_bytes(), rule)
            self.assertEqual(exclude.read_bytes(), before)
            self.assertTrue((project / ".codex/agents").is_symlink())

    def test_ambiguous_user_backup_glob_stops_legacy_migration(self):
        import subprocess
        from ai_agent_fabric import codex_project, project_install, project_update
        source = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as root:
            project = Path(root).resolve() / "project"
            project.mkdir()
            subprocess.run(["git", "init", "-q", str(project)], check=True)
            preview = project_install.project_install_preview(project, source, "codex")
            project_install.install_project(project, source, "codex", expected_preview_sha256=preview["preview_sha256"])
            preview = codex_project._plan(project)
            codex_project._legacy_install_codex_project(project, expected_preview_sha256=preview["preview_sha256"])
            exclude = project / ".git/info/exclude"
            exclude.write_bytes(exclude.read_bytes().replace(b"/.codex/agents\n", b""))
            ignore = project / ".gitignore"
            rule = b"*.user-*.3\n"
            ignore.write_bytes(rule)
            before = exclude.read_bytes()
            with self.assertRaisesRegex(ValueError, "owner reconciliation"):
                project_update.project_codex_migration_preview(project)
            self.assertEqual(ignore.read_bytes(), rule)
            self.assertEqual(exclude.read_bytes(), before)
            self.assertTrue((project / ".codex/agents").is_symlink())

    def test_apply_stops_if_managed_agent_changes_after_preview(self):
        from unittest import mock
        from ai_agent_fabric import codex_project, distribution, project_install, project_update
        source = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as root:
            project = Path(root).resolve() / "project"
            project.mkdir()
            with mock.patch.object(distribution, "_source_version", return_value="0.1.31"):
                preview = project_install.project_install_preview(project, source, "codex")
                project_install.install_project(project, source, "codex", expected_preview_sha256=preview["preview_sha256"])
            preview = codex_project.codex_project_preview(project)
            codex_project.install_codex_project(project, expected_preview_sha256=preview["preview_sha256"])
            preview = project_update.project_update_preview(project, source)
            agent = project / ".codex/agents/socrates.toml"
            agent.write_bytes(b"local user edit")
            with (mock.patch("ai_agent_fabric.project_processes.active_project_processes", return_value=[]),
                  self.assertRaisesRegex(ValueError, r"Managed Codex.*socrates\.toml.*back up.*replaces")):
                project_update.update_project_only(project, source, expected_preview_sha256=preview["preview_sha256"], offline_confirmed=True)
            self.assertEqual(agent.read_bytes(), b"local user edit")
            self.assertFalse((project / project_update.UPDATE_JOURNAL).exists())
            self.assertFalse(agent.with_name(agent.name + ".user-backup.1").exists())
