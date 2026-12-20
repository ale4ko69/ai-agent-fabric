"""Update a genuine historical project-only release and its owned adapter."""

import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

from ai_agent_fabric import codex_project, distribution, project_install, project_update
import test_project_update_preservation as preservation
import test_project_update_phases as phases


class HistoricalAdapterUpdateTest(unittest.TestCase):
    def test_actual_0131_release_with_installed_adapter(self):
        if not shutil.which("git"):
            self.skipTest("Git is unavailable")
        archive = subprocess.run(["git", "-C", str(phases.SOURCE), "archive", "bf7c715"], capture_output=True, check=False)
        if archive.returncode:
            self.skipTest("Historical 0.1.31 source object is unavailable")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            target = root / "link-target"
            target.mkdir()
            probe = root / "link-probe"
            try:
                os.symlink(target, probe, target_is_directory=True)
            except OSError as error:
                self.skipTest(f"Native directory symlinks unavailable: {error}")
            if os.name == "nt":
                os.rmdir(probe)
            else:
                probe.unlink()
            old_source, project = root / "old-source", root / "project"
            old_source.mkdir()
            project.mkdir()
            with tarfile.open(fileobj=io.BytesIO(archive.stdout), mode="r:") as bundle:
                for member in bundle.getmembers():
                    destination = (old_source / member.name).resolve()
                    if not destination.is_relative_to(old_source) or member.issym() or member.islnk():
                        self.fail("Unsafe historical fixture archive")
                bundle.extractall(old_source)
            runner = [sys.executable, "-I", "-S", "-B", str(old_source / "scripts/run-fabric.py"),
                      "project", "install", str(project), "--source", str(old_source), "--client", "codex"]
            initial = subprocess.run([*runner, "--preview", "--json"], capture_output=True, text=True, check=True)
            subprocess.run([*runner, "--apply", "--expected-preview-sha256", json.loads(initial.stdout)["preview_sha256"], "--json"],
                           capture_output=True, text=True, check=True)
            launcher = [sys.executable, "-I", "-S", "-B", str(project / project_install.LAUNCHER)]
            adapter = [*launcher, "project", "codex-install", str(project)]
            adapter_preview = subprocess.run([*adapter, "--preview", "--json"], capture_output=True, text=True, check=True)
            subprocess.run([*adapter, "--apply", "--expected-preview-sha256", json.loads(adapter_preview.stdout)["preview_sha256"], "--json"],
                           capture_output=True, text=True, check=True)
            # Migrate a second genuine pre-Daedalus v1 adapter before updating its
            # runtime. Its pinned release owns eight personas, not nine.
            legacy_project = root / "legacy-project"
            legacy_project.mkdir()
            old_runner = [sys.executable, "-I", "-S", "-B", str(old_source / "scripts/run-fabric.py"),
                          "project", "install", str(legacy_project), "--source", str(old_source), "--client", "codex"]
            old_preview = subprocess.run([*old_runner, "--preview", "--json"], capture_output=True, text=True, check=True)
            subprocess.run([*old_runner, "--apply", "--expected-preview-sha256", json.loads(old_preview.stdout)["preview_sha256"], "--json"], capture_output=True, text=True, check=True)
            old_launcher = [sys.executable, "-I", "-S", "-B", str(legacy_project / project_install.LAUNCHER), "project", "codex-install", str(legacy_project)]
            old_adapter = subprocess.run([*old_launcher, "--preview", "--json"], capture_output=True, text=True, check=True)
            subprocess.run([*old_launcher, "--apply", "--expected-preview-sha256", json.loads(old_adapter.stdout)["preview_sha256"], "--json"], capture_output=True, text=True, check=True)
            with mock.patch("ai_agent_fabric.project_processes.active_project_processes", return_value=[]):
                legacy_plan = project_update.project_codex_migration_preview(legacy_project)
                self.assertEqual(len(legacy_plan["new_receipt"]["files"]), 8)
                project_update.migrate_project_codex(legacy_project, expected_preview_sha256=legacy_plan["preview_sha256"], offline_confirmed=True)
            self.assertEqual(codex_project.codex_project_status(legacy_project)["file_installation"], "installed")
            self.assertFalse((legacy_project / ".codex/agents/daedalus.toml").exists())
            (project / ".codex/config.toml").write_bytes(b"owner configuration")
            database = project / ".agent-fabric/memory.db"
            shutil.copyfile(phases.SOURCE / "tests/fixtures/fabric-0.1.31-memory.sqlite", database)
            (project / "owner-data.bin").write_bytes(bytes(range(256)))
            files_before, memory_before = preservation.owner_files(project), preservation.memory_snapshot(database)
            preview = project_update.project_update_preview(project, phases.SOURCE)
            self.assertEqual(preview["from_release"], "0.1.31")
            self.assertEqual(preview["adapter"]["state"], "installed")
            self.assertEqual(len(preview["adapter"]["old_links"]), 3)  # historical v1 adapter
            self.assertEqual(len(preview["adapter"]["new_links"]), 3)
            with mock.patch("ai_agent_fabric.project_processes.active_project_processes", return_value=[]):
                result = project_update.update_project_only(project, phases.SOURCE,
                    expected_preview_sha256=preview["preview_sha256"], offline_confirmed=True)
            self.assertEqual(result["status"], "updated")
            self.assertEqual(project_install.load_project_installation(project)["fabric_release"], distribution._source_version(phases.SOURCE))
            self.assertEqual(codex_project.codex_project_status(project)["file_installation"], "installed")
            for name, data in files_before.items():
                self.assertEqual((project / name).read_bytes(), data, name)
            rows = preservation.existing_table_rows(database, {name: cols for name, (cols, _) in memory_before.items()})
            self.assertEqual(rows, {name: data for name, (_, data) in memory_before.items()})
            with mock.patch("ai_agent_fabric.project_processes.active_project_processes", return_value=[]):
                migration = project_update.project_codex_migration_preview(project)
                project_update.migrate_project_codex(project, expected_preview_sha256=migration["preview_sha256"], offline_confirmed=True)
            self.assertEqual((project / ".codex/config.toml").read_bytes(), b"owner configuration")
            self.assertFalse((project / ".codex/agents").is_symlink())
            self.assertEqual(codex_project.codex_project_status(project)["file_installation"], "installed")
