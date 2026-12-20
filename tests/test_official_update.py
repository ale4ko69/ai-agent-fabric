"""Official acquisition fixtures: fake provider, isolated local update transaction."""
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from http.client import BadStatusLine
from io import BytesIO, StringIO
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import zipfile

from ai_agent_fabric import __main__ as cli, distribution, official_cache, official_publish
from ai_agent_fabric import official_release as protocol, official_stage as stage, project_install, project_update
from ai_agent_fabric import publish_workflow as workflow


SOURCE = Path(__file__).resolve().parents[1]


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


def zip_entries(*entries):
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in entries:
            archive.writestr(name, content)
    return buffer.getvalue()


class AcquisitionFixtures(unittest.TestCase):
    def test_unsafe_zip_members_are_rejected_before_extraction(self):
        link = zipfile.ZipInfo("linked")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        for entries in (
            (("../escape", b"data"),), (("C:/escape", b"data"),), (("aux.txt", b"data"),),
            (("a", b"file"), ("a/b", b"collision")), (("A/B", b"file"), ("a/c", b"case collision")),
            ((link, b"../secret"),),
        ):
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                with self.assertRaises(ValueError):
                    stage.archive_source(zip_entries(*entries), root)
                self.assertEqual(list(root.iterdir()), [])
        with tempfile.TemporaryDirectory() as directory, patch.object(stage, "MAX_EXPANDED", 5):
            with self.assertRaisesRegex(ValueError, "exceeds"):
                stage.archive_source(zip_entries(("file", b"6bytes")), Path(directory))

    def test_source_and_target_runtime_routes_are_refused_before_provider(self):
        with patch.object(sys, "argv", ["ai-agent-fabric", "publish"]), \
                patch.object(official_publish, "publish") as publish, redirect_stderr(StringIO()):
            with self.assertRaises(SystemExit):
                cli.main(project_bootstrap=True)
            publish.assert_not_called()
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory).resolve()
            with patch.object(protocol.GitHub, "configured") as provider:
                with self.assertRaisesRegex(ValueError, "outside the target"):
                    stage.official_update(target, command="update", preview=False, repair=False,
                                          digest="1" * 64, offline=True, runtime_root=target / "runtime")
                provider.assert_not_called()
            installed = target / ".agent-fabric/runtime/releases/0.1.40"
            with patch.object(project_install, "__file__", str(installed / "src/ai_agent_fabric/project_install.py")), \
                    patch.object(project_install, "load_project_installation",
                                 return_value={"fabric_home": str(installed.parent.parent), "fabric_release": installed.name}):
                args = SimpleNamespace(command="project", project_command="recover", source=None)
                with self.assertRaisesRegex(ValueError, "outside the target"):
                    project_install.restrict_runtime_command(args, target)

    def test_installed_no_source_defaults_to_preview(self):
        with patch.object(sys, "argv", ["ai-agent-fabric", "project", "update", "fake-target", "--json"]), \
                patch.object(official_publish, "installed_runtime", return_value=Path("trusted-install")), \
                patch.object(stage, "official_update", return_value={"status": "preview"}) as update, \
                redirect_stdout(StringIO()) as output:
            cli.main(installed_dispatch=True)
        update.assert_called_once_with("fake-target", command="update", preview=True, repair=False,
                                       digest=None, offline=False, runtime_root=Path("trusted-install"))
        self.assertIn('"status": "preview"', output.getvalue())

    @unittest.skipUnless(shutil.which("git"), "Git required for the detached updater fixture")
    def test_reviewed_runner_checks_pin_and_import_inventory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            runner = root / "scripts/run-fabric.py"
            runner.parent.mkdir()
            shutil.copyfile(SOURCE / "scripts/run-fabric.py", runner)
            package = root / "src/ai_agent_fabric"
            package.mkdir(parents=True)
            (package / "__init__.py").touch()
            module = package / "__main__.py"
            module.write_bytes(b"def main(**kwargs):\n    print('verified runtime fixture')\n")

            def git(*args):
                return subprocess.check_output(["git", "-c", "core.autocrlf=false", *args], cwd=root).strip().decode()

            git("init")
            git("add", ".")
            git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                "-c", "commit.gpgsign=false", "commit", "-m", "Updater fixture")
            sha = git("rev-parse", "HEAD")

            def run(pin):
                return subprocess.run([sys.executable, "-I", "-S", "-B", str(runner), "--reviewed-updater-sha",
                                       pin, "project", "update", "fixture-target"], cwd=root,
                                      capture_output=True, text=True, check=False)

            self.assertIn("must be detached", run(sha).stderr)
            git("checkout", "--detach", sha)
            self.assertIn("independently reviewed SHA", run("0" * 40).stderr)
            self.assertEqual(run(sha).stdout.strip(), "verified runtime fixture")
            extra = root / "src/extra.py"
            extra.touch()
            self.assertIn("extra or non-ordinary", run(sha).stderr)
            extra.unlink()
            module.write_bytes(b"raise AssertionError('untrusted source executed')\n")
            refused = run(sha)
            self.assertNotEqual(refused.returncode, 0)
            self.assertIn("bytes differ", refused.stderr)
            self.assertNotIn("untrusted source executed", refused.stderr)

    def test_external_no_source_dispatch_requires_reviewed_checkout(self):
        argv = ["ai-agent-fabric", "project", "update", "fake-target", "--json"]
        with patch.object(sys, "argv", argv), patch.object(stage, "official_update",
                return_value={"status": "preview"}) as update, redirect_stderr(StringIO()), redirect_stdout(StringIO()):
            with self.assertRaises(SystemExit):
                cli.main(project_bootstrap=True)
            update.assert_not_called()
            cli.main(project_bootstrap=True, reviewed_updater_root=Path("reviewed-checkout"))
        update.assert_called_once_with("fake-target", command="update", preview=True, repair=False,
                                       digest=None, offline=False, runtime_root=Path("reviewed-checkout"),
                                       external_checkout=True)

    def test_official_update_reports_malformed_http_without_a_traceback(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            target = root / "target"
            target.mkdir()
            api = protocol.GitHub()
            with patch.object(sys, "argv", ["ai-agent-fabric", "project", "update", str(target), "--json"]), \
                    patch.object(official_publish, "installed_runtime", return_value=root / "installed/releases/test"), \
                    patch.object(protocol.GitHub, "configured", return_value=api), \
                    patch.object(api.opener, "open", side_effect=BadStatusLine("provider details")) as opened, \
                    redirect_stderr(StringIO()) as diagnostic:
                with self.assertRaises(SystemExit) as stopped:
                    cli.main(installed_dispatch=True)
            self.assertEqual(stopped.exception.code, 2)
            self.assertIn("operation is unconfirmed", diagnostic.getvalue())
            self.assertNotIn("provider details", diagnostic.getvalue())
            opened.assert_called_once()
            self.assertEqual(list(target.iterdir()), [])


@unittest.skipUnless(os.name in ("posix", "nt"), "anchored release cache required")
class OfficialTransactionFixtures(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        base = Path(scratch.name).resolve()
        self.target, self.cache, source = base / "target", base / "test-cache", base / "candidate"
        for path in (self.target, self.cache, source):
            path.mkdir(mode=0o700)
        self.runtime = base / "installed/releases/0.1.39"
        self.runtime.mkdir(parents=True)
        with patch.object(distribution, "_source_version", return_value="0.1.38"):
            preview = project_install.project_install_preview(self.target, SOURCE, "codex")
            project_install.install_project(self.target, SOURCE, "codex",
                                            expected_preview_sha256=preview["preview_sha256"])
        for name in distribution.RELEASE_ASSETS:
            distribution._copy_asset(SOURCE, source, name)
        pyproject = source / "pyproject.toml"
        pyproject.write_text(pyproject.read_text(encoding="utf-8").replace(
            f'version = "{distribution._source_version(SOURCE)}"', 'version = "0.1.40"'), encoding="utf-8")
        (source / "scripts/run-fabric.py").write_text('raise AssertionError("candidate runner executed")\n', encoding="utf-8")
        (source / "src/ai_agent_fabric/__init__.py").write_text(
            'raise AssertionError("candidate package imported")\n', encoding="utf-8")
        self.source_entries = [(name, (source / name).read_bytes()) for name in sorted(stage.source_inventory(source))]
        files, _, manifest_digest = project_update._release_snapshot(source, source, "0.1.40")
        prefix = ".agent-fabric/runtime/releases/0.1.40/"
        self.runtime_entries = [(stage.PRODUCER_RUNTIME + name.removeprefix(prefix), data)
                                for name, data in files.items() if name.startswith(prefix)]
        self.archive = zip_entries(*self.source_entries, *self.runtime_entries)
        self.identity = {"version": "0.1.40", "tag": "0.1.40", "release_id": 23,
                         "archive_asset_id": 21, "metadata_asset_id": 22,
                         "archive_sha256": protocol.sha256(self.archive),
                         "source_sha256": distribution.release_source_digest(source),
                         "runtime_manifest_sha256": manifest_digest}
        self.rows = [self.row(24, "0.1.41", []), self.row(23, "0.1.40", [21, 22])]
        self.api = Mock()
        self.api.request.return_value = {"id": protocol.REPO_ID, "default_branch": "main", "full_name": protocol.REPO,
                                         "html_url": f"https://github.com/{protocol.REPO}"}
        self.api.pages.side_effect = lambda route: iter(self.rows)

        @contextmanager
        def fixture_cache(*, protected):
            with private_fixture(self.cache) as cache:
                yield cache

        self.verifier = Mock(side_effect=lambda _api, selected: (self.identity, self.archive)
                             if selected == self.identity["release_id"] else self.fail("unexpected release selection"))
        for patcher in (patch.object(stage, "verify_release", self.verifier), patch.object(stage, "cache_root", fixture_cache),
                        patch("ai_agent_fabric.project_processes.active_project_processes", return_value=[])):
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def row(release_id, version, ids):
        return {"id": release_id, "tag_name": version, "draft": False, "prerelease": False, "published_at": "fixture",
                "assets": [{"id": asset, "name": name}
                           for asset, name in zip(ids, (f"ai-agent-fabric-{version}.zip", protocol.META))]}

    def run_official(self, *, command="update", preview=True, digest=None, offline=False, repair=False,
                     external_checkout=False):
        return stage.official_update(self.target, command=command, preview=preview, repair=repair,
                                     digest=digest, offline=offline, runtime_root=self.runtime, api=self.api,
                                     external_checkout=external_checkout)

    def snapshot(self):
        return {path.relative_to(self.target).as_posix(): None if path.is_dir() else path.read_bytes()
                for path in self.target.rglob("*")}

    def test_preview_zero_target_changes_and_integrity_failure_never_downgrades(self):
        before = self.snapshot()
        result = self.run_official()
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(result["from_release"], "0.1.38")
        self.assertEqual(result["to_release"], "0.1.40")
        self.assertEqual(result["excluded_releases"][0]["release_id"], 24)
        self.rows[0] = self.row(24, "0.1.41", [101, 102])
        self.verifier.side_effect = ValueError("selected complete release has bad asset digest")
        with self.assertRaisesRegex(ValueError, "bad asset digest"):
            self.run_official()
        self.verifier.assert_called_with(self.api, 24)
        self.assertEqual(self.snapshot(), before)

    def test_preview_normalizes_malformed_deflate_without_touching_target(self):
        buffer = BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
            bundle.writestr("file", b"content")
        damaged = bytearray(buffer.getvalue())
        damaged[30 + len("file")] = 0x07  # First DEFLATE block uses the reserved block type.
        self.archive = bytes(damaged)
        self.identity["archive_sha256"] = protocol.sha256(self.archive)
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "ZIP integrity failure: malformed DEFLATE"):
            self.run_official()
        self.assertEqual(self.snapshot(), before)

    def test_original_package_proof_is_independent_of_updater_compatibility(self):
        original = project_update._release_snapshot

        def incompatible(*args):
            files, dirs, _ = original(*args)
            return files, dirs, "0" * 64

        before = self.snapshot()
        with patch.object(project_update, "_release_snapshot", side_effect=incompatible) as snapshot, \
                tempfile.TemporaryDirectory() as folder:
            workflow.verify_package(self.archive, self.identity, Path(folder).resolve())
            snapshot.assert_not_called()
            with self.assertRaisesRegex(ValueError, "incompatible with this trusted updater"):
                self.run_official()
        self.assertEqual(self.snapshot(), before)

    def test_missing_or_tampered_original_proof_cannot_be_reconstructed(self):
        manifest = stage.PRODUCER_RUNTIME + stage.MANIFEST
        for entries, reason in (
            ([], "lacks original producer runtime manifest proof"),
            ([(name, b"changed" if name == manifest else data) for name, data in self.runtime_entries],
             "Original producer runtime manifest digest mismatch"),
            (self.runtime_entries + [(stage.PRODUCER_RUNTIME + "extra.txt", b"not declared")],
             "Original producer runtime file set or file digests mismatch"),
        ):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as folder, \
                    patch.object(project_update, "_release_snapshot") as snapshot:
                with self.assertRaisesRegex(ValueError, reason):
                    workflow.verify_package(zip_entries(*self.source_entries, *entries),
                                            self.identity, Path(folder).resolve())
                snapshot.assert_not_called()

    def test_cache_inside_target_is_refused_before_any_mkdir(self):
        before = self.snapshot()
        with patch.object(official_cache, "_profile_home", return_value=self.target):
            with self.assertRaisesRegex(ValueError, "overlaps"):
                with official_cache.cache_root(protected=(self.target,)):
                    self.fail("cache should not be opened")
        self.assertEqual(self.snapshot(), before)

    @unittest.skipUnless(os.name == "posix", "POSIX ancestor-replacement fixture")
    def test_replaced_cache_parent_never_redirects_extraction_into_target(self):
        with private_fixture(self.cache) as cache:
            with cache.child("parent", create=True) as parent:
                parent.path.rename(self.cache / "displaced")
                parent.path.symlink_to(self.target, target_is_directory=True)
                before = self.snapshot()
                with self.assertRaisesRegex(ValueError, "ancestor was replaced"):
                    stage.archive_source(zip_entries(("placed", b"data")), parent)
                self.assertEqual(self.snapshot(), before)

    @unittest.skipUnless(os.name == "posix", "POSIX protected path revalidation fixture")
    def test_target_replacement_after_overlap_check_blocks_receipt_write(self):
        from ai_agent_fabric.official_cache import _Protection
        with private_fixture(self.target) as guard, private_fixture(self.cache) as cache:
            cache.protection = _Protection(self.cache, (guard,))
            cache.protection(cache)
            self.target.rename(self.target.with_name("displaced"))
            self.target.mkdir()
            with self.assertRaisesRegex(ValueError, "ancestor was replaced"):
                cache.write_record("receipt.json", b"data")
            self.assertEqual(list(self.target.iterdir()), [])
            self.assertEqual(list(self.cache.iterdir()), [])

    def test_actual_transaction_manifest_mismatch_blocks_preview_receipt(self):
        original = project_update._release_snapshot

        def mismatch(project, source, version):
            files, dirs, digest = original(project, source, version)
            return files, dirs, "0" * 64 if project == self.target else digest

        before = self.snapshot()
        with patch.object(project_update, "_release_snapshot", side_effect=mismatch):
            with self.assertRaisesRegex(ValueError, "Actual transaction snapshot differs"):
                self.run_official()
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(list(self.cache.rglob("*.json")))

    def test_apply_binds_receipt_not_latest_and_requires_confirmation(self):
        before = self.snapshot()
        result = self.run_official()
        preview = result["preview_sha256"]
        self.rows.insert(0, self.row(40, "0.1.50", [31, 32]))
        with self.assertRaisesRegex(ValueError, "maintained offline"):
            self.run_official(preview=False, digest=preview)
        with self.assertRaises(FileNotFoundError):
            self.run_official(preview=False, digest="0" * 64, offline=True)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.run_official(preview=False, digest=preview, offline=True)["status"], "updated")
        self.verifier.assert_called_with(self.api, 23)
        self.assertEqual(self.api.pages.call_count, 1)

    def test_interrupted_recovery_refetches_only_exact_stage_and_rechecks_receipt(self):
        with self.assertRaisesRegex(ValueError, "original trusted --source"):
            self.run_official(command="recover", external_checkout=True)
        self.api.request.assert_not_called()
        preview = self.run_official(external_checkout=True)
        with patch.object(project_update, "_run_forward", side_effect=OSError("simulated crash")):
            with self.assertRaisesRegex(OSError, "simulated crash"):
                self.run_official(preview=False, digest=preview["preview_sha256"], offline=True, external_checkout=True)
        # Simulate loss of the entire reproducible cache, including the receipt.
        shutil.rmtree(self.cache / "private")
        self.rows.insert(0, self.row(40, "0.1.50", [31, 32]))
        before = self.snapshot()
        recovery = self.run_official(command="recover", external_checkout=True)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(recovery["source_root"], preview["source_root"])
        self.assertEqual(recovery["official_release"], self.identity)
        self.assertEqual(self.api.pages.call_count, 1)
        with self.assertRaisesRegex(ValueError, "maintained offline"):
            self.run_official(command="recover", preview=False, repair=True, digest=recovery["preview_sha256"],
                              external_checkout=True)
        with self.assertRaisesRegex(ValueError, "Recovery preview changed"):
            self.run_official(command="recover", preview=False, repair=True, offline=True, digest=preview["preview_sha256"])
        self.verifier.side_effect = None
        self.verifier.return_value = ({**self.identity, "archive_asset_id": 50}, self.archive)
        with self.assertRaisesRegex(ValueError, "release or asset identity changed"):
            self.run_official(command="recover")
        self.verifier.return_value = (self.identity, self.archive)
        result = self.run_official(command="recover", preview=False, repair=True, offline=True,
                                   digest=recovery["preview_sha256"], external_checkout=True)
        self.assertEqual(result["status"], "repaired")

    def test_external_recovery_rejects_local_source_journal_with_guidance(self):
        journal = self.target / project_update.UPDATE_JOURNAL
        journal.parent.mkdir(parents=True, exist_ok=True)
        journal.write_text('{"plan":{}}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "original trusted --source"):
            self.run_official(command="recover", external_checkout=True)
        self.api.request.assert_not_called()

    def test_missing_preview_receipt_fails_closed_before_apply(self):
        preview = self.run_official(external_checkout=True)
        shutil.rmtree(self.cache / "private")
        before = self.snapshot()
        with self.assertRaises((FileNotFoundError, OSError, ValueError)):
            self.run_official(preview=False, digest=preview["preview_sha256"], offline=True,
                              external_checkout=True)
        self.assertEqual(self.snapshot(), before)

    def test_recovery_rejects_changed_journal_during_refetch_after_cache_loss(self):
        preview = self.run_official(external_checkout=True)
        with patch.object(project_update, "_run_forward", side_effect=OSError("simulated crash")):
            with self.assertRaisesRegex(OSError, "simulated crash"):
                self.run_official(preview=False, digest=preview["preview_sha256"], offline=True,
                                  external_checkout=True)
        shutil.rmtree(self.cache / "private")
        journal = self.target / project_update.UPDATE_JOURNAL
        original = journal.read_bytes()
        def change_journal(_api, release_id):
            self.assertEqual(release_id, self.identity["release_id"])
            journal.write_bytes(original + b" ")
            return self.identity, self.archive
        self.verifier.side_effect = change_journal
        try:
            with self.assertRaisesRegex(ValueError, "Recovery selection changed"):
                self.run_official(command="recover", external_checkout=True)
        finally:
            journal.write_bytes(original)
