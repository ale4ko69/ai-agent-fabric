import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

from ai_agent_fabric import distribution, project_data, project_install, task_specs


SOURCE = Path(__file__).resolve().parents[1]


class ProjectDataTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def install(self, name):
        project = self.root / name
        project.mkdir()
        preview = project_install.project_install_preview(project, SOURCE, "codex")
        project_install.install_project(project, SOURCE, "codex", expected_preview_sha256=preview["preview_sha256"])
        return project

    def snapshot(self, root):
        return {p.relative_to(root).as_posix(): ("directory" if p.is_dir() else hashlib.sha256(p.read_bytes()).hexdigest())
                for p in root.rglob("*") if p.is_file() or p.is_dir()}

    def test_contract_shape_and_empty_harness(self):
        project = self.install("one")
        task_specs.create_task(project, "First task", "planned", "first-task")
        signals = project / ".agent-fabric/harness/signals.jsonl"
        signals.parent.mkdir(parents=True, exist_ok=True)
        signals.write_bytes(b"")
        result = project_data.project_data(project)
        schema = json.loads((SOURCE / "schemas/project-data-v1.schema.json").read_text(encoding="utf-8"))
        self.assertEqual(set(result), set(schema["required"]))
        self.assertEqual(result["schema_version"], 1)
        self.assertEqual(set(result["sources"]), set(schema["properties"]["sources"]["required"]))
        for source in result["sources"].values():
            self.assertEqual(set(source), {"status", "observed_at", "data", "reason"})
            self.assertIn(source["status"], {"available", "unavailable", "unsupported", "error", "unknown"})
            if source["status"] != "available":
                self.assertIsNone(source["data"])
        self.assertEqual(result["sources"]["tasks"]["data"], [{"id": "first-task", "title": "First task", "work_class": "planned"}])
        self.assertEqual(result["sources"]["harness"]["data"]["snapshot_sha256"], hashlib.sha256(b"").hexdigest())
        self.assertEqual(result["sources"]["harness"]["data"]["signals"], [])
        self.assertEqual(result["sources"]["harness"]["data"]["signal_count"], 0)
        self.assertEqual(result["sources"]["health"]["status"], "unsupported")
        for name in ("lifecycle", "guards"):
            self.assertEqual(result["sources"][name]["status"], "unavailable" if os.name == "nt" else "unsupported")

    def test_harness_signals_are_bounded_and_malformed_fails_closed(self):
        project = self.install("signals")
        path = project / ".agent-fabric/harness/signals.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        signal = {"at": "2026-01-01T00:00:00Z", "category": "instruction-missed", "task_id": None, "artifact": None}
        # Use the project's actual category registry to avoid inventing values.
        from ai_agent_fabric.harness import RETROSPECTIVE_SIGNAL_CATEGORIES
        signal["category"] = sorted(RETROSPECTIVE_SIGNAL_CATEGORIES)[0]
        path.write_text((json.dumps(signal) + "\n") * 101, encoding="utf-8")
        result = project_data.project_data(project)["sources"]["harness"]
        self.assertEqual(result["status"], "available")
        self.assertEqual(result["data"]["signal_count"], 101)
        self.assertEqual(result["data"]["signals"], [signal] * 100)
        path.write_text('{bad}\n', encoding="utf-8")
        result = project_data.project_data(project)["sources"]["harness"]
        self.assertEqual(result["status"], "error")
        self.assertIsNone(result["data"])

    def test_isolation_and_no_writes(self):
        a, b = self.install("a"), self.install("b")
        task_specs.create_task(a, "Only A", "planned", "only-a")
        task_specs.create_task(b, "Only B", "small-bug", "only-b")
        before = self.snapshot(self.root)
        with mock.patch("sqlite3.connect", side_effect=AssertionError("snapshot opened SQLite")):
            output_a = project_data.project_data(a)
            output_b = project_data.project_data(b)
        self.assertEqual(before, self.snapshot(self.root))
        self.assertEqual([x["id"] for x in output_a["sources"]["tasks"]["data"]], ["only-a"])
        self.assertEqual([x["id"] for x in output_b["sources"]["tasks"]["data"]], ["only-b"])
        self.assertNotIn("Only B", json.dumps(output_a))
        self.assertEqual(output_a["sources"]["harness"]["status"], "unavailable")

    def test_unbound_and_unsupported_release_fail_closed(self):
        empty = self.root / "empty"
        empty.mkdir()
        result = project_data.project_data(empty)
        self.assertNotEqual(result["sources"]["project"]["status"], "available")
        self.assertTrue(all(value["data"] is None for value in result["sources"].values()))
        project = self.install("old")
        with mock.patch.object(project_data, "_CONTRACT", "schemas/not-in-old-release.json"):
            result = project_data.project_data(project)
        self.assertTrue(all(value["status"] == "unsupported" and value["data"] is None for value in result["sources"].values()))

    def test_malformed_metadata_and_missing_required_artifact(self):
        project = self.install("project")
        package = task_specs.create_task(project, "Task", "planned", "task")
        metadata = package / "task.json"
        original = json.loads(metadata.read_text(encoding="utf-8"))
        for field, value in (("schema_version", True), ("tracker", {}), ("workflow", {})):
            altered = dict(original)
            altered[field] = value
            metadata.write_text(json.dumps(altered), encoding="utf-8")
            self.assertEqual(project_data.project_data(project)["sources"]["tasks"]["status"], "error")
        metadata.write_text(json.dumps(original), encoding="utf-8")
        (package / "plan.md").unlink()
        result = project_data.project_data(project)["sources"]["tasks"]
        self.assertEqual(result["status"], "error")
        self.assertIsNone(result["data"])
        self.assertNotIn(str(project), json.dumps(result))

    def test_task_artifact_escape_and_dangling_active_link(self):
        project = self.install("project")
        package = task_specs.create_task(project, "Task", "planned", "task")
        outside = self.root / "outside.md"
        outside.write_text("outside", encoding="utf-8")
        artifact = package / "plan.md"
        artifact.unlink()
        try:
            artifact.symlink_to(outside)
        except OSError as error:
            self.skipTest(f"symlink creation unavailable: {error}")
        self.assertEqual(project_data.project_data(project)["sources"]["tasks"]["status"], "error")
        other = self.install("other")
        active = other / "docs/specs/active"
        active.parent.mkdir(parents=True, exist_ok=True)
        try:
            active.symlink_to(self.root / "missing", target_is_directory=True)
        except OSError as error:
            self.skipTest(f"directory symlink creation unavailable: {error}")
        self.assertEqual(project_data.project_data(other)["sources"]["tasks"]["status"], "error")

    def test_project_launcher_permits_data_and_rejects_other_target(self):
        project, other = self.install("project"), self.install("other")
        launcher = project / project_install.LAUNCHER
        def run(target):
            return subprocess.run([sys.executable, "-I", "-S", "-B", str(launcher), "project", "data", str(target), "--json"],
                                  capture_output=True, text=True, encoding="utf-8", check=False)
        own = run(project)
        self.assertEqual(own.returncode, 0, own.stderr)
        self.assertEqual(json.loads(own.stdout)["schema_version"], 1)
        self.assertNotEqual(run(other).returncode, 0)

    def test_full_schema_validation_when_validator_available(self):
        try:
            import jsonschema
        except ImportError:
            self.skipTest("jsonschema validator is unavailable")
        project = self.install("project")
        task_specs.create_task(project, "Task", "planned", "task")
        schema = json.loads((SOURCE / "schemas/project-data-v1.schema.json").read_text(encoding="utf-8"))
        jsonschema.Draft202012Validator.check_schema(schema)
        validator = jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker())
        validator.validate(project_data.project_data(project))
        signals = project / ".agent-fabric/harness/signals.jsonl"
        signals.parent.mkdir(parents=True, exist_ok=True)
        signals.write_bytes(b"")
        validator.validate(project_data.project_data(project))

    def test_user_level_and_conflicting_local_home(self):
        home = self.root / "home"
        project = self.root / "global-project"
        project.mkdir()
        distribution.install_release(SOURCE, home, "snapshot-test")
        distribution.bind_project(project, "snapshot-test", "codex", home)
        task_specs.create_task(project, "Global task", "planned", "global-task")
        local = self.install("local-project")
        task_specs.create_task(local, "Local task", "planned", "local-task")
        before = self.snapshot(self.root)
        global_output = project_data.project_data(project, home)
        local_output = project_data.project_data(local, home)
        self.assertEqual(global_output["sources"]["project"]["status"], "available")
        self.assertEqual(global_output["sources"]["project"]["data"]["release"], "snapshot-test")
        self.assertEqual(local_output["sources"]["project"]["status"], "available")
        self.assertNotEqual(local_output["sources"]["project"]["data"]["release"], "snapshot-test")
        self.assertEqual([x["id"] for x in local_output["sources"]["tasks"]["data"]], ["local-task"])
        self.assertEqual(before, self.snapshot(self.root))

    def test_partial_invalid_binding_and_damaged_local_receipt(self):
        partial = self.root / "partial"
        partial.mkdir()
        (partial / ".agent-fabric").mkdir()
        self.assertNotEqual(project_data.project_data(partial)["sources"]["project"]["status"], "available")
        invalid = self.install("invalid")
        (invalid / ".agent-fabric/fabric-binding.json").write_text("{}", encoding="utf-8")
        result = project_data.project_data(invalid)
        self.assertNotEqual(result["sources"]["project"]["status"], "available")
        self.assertTrue(all(x["data"] is None for x in result["sources"].values()))
        damaged = self.install("damaged")
        (damaged / ".agent-fabric/project-installation.json").write_text("{}", encoding="utf-8")
        home = self.root / "fallback"
        distribution.install_release(SOURCE, home, "global-fallback")
        result = project_data.project_data(damaged, home)
        self.assertNotEqual(result["sources"]["project"]["status"], "available")
        self.assertTrue(all(x["data"] is None for x in result["sources"].values()))

    def test_actual_historical_project_release(self):
        archive = subprocess.run(["git", "-C", str(SOURCE), "archive", "bf7c715"], capture_output=True, check=False)
        if archive.returncode:
            self.skipTest("historical 0.1.31 source object unavailable")
        source = self.root / "old-source"
        source.mkdir()
        with tarfile.open(fileobj=io.BytesIO(archive.stdout), mode="r:") as bundle:
            for member in bundle.getmembers():
                if not (source / member.name).resolve().is_relative_to(source) or member.issym() or member.islnk():
                    self.fail("unsafe historical archive")
            bundle.extractall(source, filter="data")
        project = self.root / "old-project"
        project.mkdir()
        launcher = [sys.executable, "-I", "-S", "-B", str(source / "scripts/run-fabric.py")]
        preview = subprocess.run(launcher + ["project", "install", str(project), "--source", str(source), "--client", "codex", "--preview", "--json"], capture_output=True, text=True, check=True)
        digest = json.loads(preview.stdout)["preview_sha256"]
        subprocess.run(launcher + ["project", "install", str(project), "--source", str(source), "--client", "codex", "--apply", "--expected-preview-sha256", digest, "--json"], capture_output=True, text=True, check=True)
        before = self.snapshot(project)
        result = project_data.project_data(project)
        self.assertTrue(all(x["status"] == "unsupported" and x["data"] is None for x in result["sources"].values()))
        self.assertEqual(before, self.snapshot(project))


if __name__ == "__main__":
    unittest.main()
