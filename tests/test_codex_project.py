import copy
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

try:
    import tomllib
except ImportError:
    try:
        import tomli as tomllib
    except ImportError:
        tomllib = None

try:
    import jsonschema
except ImportError:
    jsonschema = None

from ai_agent_fabric import client_launch, codex_project, copilot_project, distribution, project_install
from ai_agent_fabric.entrypoints import observe_tasks, prepare_project_root_route, process_project_root_host_result, restore_task, start_task
from ai_agent_fabric.memory import claim_socrates_chat, connect, get_project_root_chat, initialize, migrate_connection, record, transfer_socrates_chat
from ai_agent_fabric.socrates import transition_step
from ai_agent_fabric.task_export_contract import collect


SOURCE = Path(__file__).resolve().parents[1]


class CodexProjectTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.project = self.root / "project with spaces"
        self.project.mkdir()
        preview = project_install.project_install_preview(self.project, SOURCE, "codex")
        installed = project_install.install_project(self.project, SOURCE, "codex", expected_preview_sha256=preview["preview_sha256"])
        self.release = Path(installed["fabric_home"]) / "releases" / installed["fabric_release"]

    def apply_adapter(self) -> dict:
        """Применять только digest отдельного adapter preview в temp fixture."""
        preview = codex_project.codex_project_preview(self.project)
        return codex_project.install_codex_project(self.project, expected_preview_sha256=preview["preview_sha256"])

    def launcher(self, *arguments: str) -> subprocess.CompletedProcess:
        """Тестировать только scoped runtime CLI, не Codex/App executable."""
        return subprocess.run(
            [sys.executable, "-I", "-S", "-B", str(self.project / project_install.LAUNCHER), *arguments],
            capture_output=True, text=True, encoding="utf-8", check=False,
        )

    def test_project_root_schema_migrates_idempotently_from_version_18(self) -> None:
        initialize(self.project)
        connection = connect(self.project, create=False)
        try:
            connection.execute("DROP TABLE project_root_chats")
            connection.execute("PRAGMA user_version=18")
            connection.commit()
            migrate_connection(connection)
            migrate_connection(connection)
            connection.commit()
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            table = connection.execute("SELECT type FROM sqlite_master WHERE name='project_root_chats'").fetchone()
        finally:
            connection.close()
        self.assertEqual(version, 19)
        self.assertEqual(table["type"], "table")

    def test_root_host_protocol_requires_exact_identity_and_acknowledged_receipt(self) -> None:
        started = start_task(self.project, "Root protocol task", "small-bug", "root-protocol")
        initial = prepare_project_root_route(self.project, started["task_id"], "Root protocol task", "codex")
        request = initial["host_request"]
        not_found = {
            "request_id": request["request_id"], "action": request["action"],
            "project_ref": request["project_ref"], "client": request["client"], "task_id": request["task_id"],
            "outcome": "not-found", "discovery_complete": True, "candidate_thread_ids": [],
            "project_thread_ids": [], "unverified_thread_ids": [], "root_identity_scan_complete": True,
            "project_verified": True, "client_verified": True, "verification_ref": "project-thread-scan:scan-1",
        }
        create_step = process_project_root_host_result(self.project, request, not_found)
        self.assertEqual(create_step["status"], "host-request-required")
        create_request = create_step["host_request"]
        self.assertEqual(create_request["action"], "create-root")
        created = {
            "request_id": create_request["request_id"], "action": create_request["action"],
            "project_ref": create_request["project_ref"], "client": create_request["client"],
            "task_id": create_request["task_id"], "outcome": "created", "thread_id": "codex-thread-real-17",
            "project_thread_ids": ["codex-thread-real-17"], "candidate_thread_ids": ["codex-thread-real-17"],
            "unverified_thread_ids": [], "root_identity_scan_complete": True,
            "project_verified": True, "client_verified": True, "identity_verified": True,
            "matched_root_marker": create_request["root_marker"],
            "verification_ref": "thread-read:codex-thread-real-17",
        }
        delivery_step = process_project_root_host_result(self.project, create_request, created)
        delivery_request = delivery_step["host_request"]
        self.assertEqual(delivery_request["action"], "deliver-task")
        delivered = {
            "request_id": delivery_request["request_id"], "action": delivery_request["action"],
            "project_ref": delivery_request["project_ref"], "client": delivery_request["client"],
            "task_id": delivery_request["task_id"], "outcome": "delivered", "acknowledged": True,
            "acknowledged_task_id": delivery_request["task_id"],
            "thread_id": delivery_request["expected_thread_id"],
            "project_verified": True, "client_verified": True, "identity_verified": True,
            "verification_ref": delivery_request["verification_ref"], "receipt_ref": "thread-read:item-9",
        }
        result = process_project_root_host_result(self.project, delivery_request, delivered)
        self.assertEqual((result["status"], result["thread_id"]), ("delivered", "codex-thread-real-17"))
        saved = get_project_root_chat(self.project, "codex")
        self.assertEqual(saved["last_task_id"], "root-protocol")
        self.assertEqual(saved["receipt_ref"], "thread-read:item-9")

        next_started = start_task(self.project, "Second Root task", "small-bug", "second-root-task")
        reused = prepare_project_root_route(self.project, next_started["task_id"], "Second Root task", "codex")["host_request"]
        self.assertEqual(reused["expected_thread_id"], "codex-thread-real-17")
        verified_existing = {
            "request_id": reused["request_id"], "action": reused["action"], "project_ref": reused["project_ref"],
            "client": reused["client"], "task_id": reused["task_id"], "outcome": "found",
            "thread_id": "codex-thread-real-17", "candidate_thread_ids": ["codex-thread-real-17"],
            "project_thread_ids": ["codex-thread-real-17"], "unverified_thread_ids": [], "root_identity_scan_complete": True,
            "project_verified": True, "client_verified": True, "identity_verified": True,
            "matched_root_marker": reused["root_marker"],
            "verification_ref": "thread-read:codex-thread-real-17",
        }
        self.assertEqual(process_project_root_host_result(self.project, reused, verified_existing)["host_request"]["action"], "deliver-task")
        mismatched = {
            "request_id": reused["request_id"], "action": reused["action"], "project_ref": reused["project_ref"],
            "client": reused["client"], "task_id": reused["task_id"], "outcome": "found",
            "thread_id": "another-thread", "candidate_thread_ids": ["another-thread"],
            "project_thread_ids": ["another-thread"], "unverified_thread_ids": [], "root_identity_scan_complete": True,
            "project_verified": True, "client_verified": True, "identity_verified": True,
            "matched_root_marker": reused["root_marker"],
            "verification_ref": "thread-read:another-thread",
        }
        blocked = process_project_root_host_result(self.project, reused, mismatched)
        self.assertEqual(blocked["status"], "ambiguous")

    def test_root_host_ambiguity_and_unsupported_never_persist_identity(self) -> None:
        started = start_task(self.project, "Unresolved Root task", "small-bug", "unresolved-root")
        unsupported_client = prepare_project_root_route(self.project, started["task_id"], "Unresolved Root task", "copilot")
        self.assertEqual(unsupported_client["status"], "unsupported")
        request = prepare_project_root_route(self.project, started["task_id"], "Unresolved Root task", "codex")["host_request"]
        invalid_task_request = {**request, "task_id": "../outside"}
        invalid_task_result = {
            "request_id": invalid_task_request["request_id"], "action": invalid_task_request["action"],
            "project_ref": invalid_task_request["project_ref"], "client": invalid_task_request["client"],
            "task_id": invalid_task_request["task_id"], "outcome": "unsupported",
        }
        with self.assertRaisesRegex(ValueError, "ASCII kebab-case"):
            process_project_root_host_result(self.project, invalid_task_request, invalid_task_result)
        ambiguous = {
            "request_id": request["request_id"], "action": request["action"], "project_ref": request["project_ref"],
            "client": request["client"], "task_id": request["task_id"], "outcome": "ambiguous",
            "candidate_thread_ids": ["thread-a", "thread-b"],
        }
        self.assertEqual(process_project_root_host_result(self.project, request, ambiguous)["status"], "ambiguous")
        incomplete_scan = {
            "request_id": request["request_id"], "action": request["action"], "project_ref": request["project_ref"],
            "client": request["client"], "task_id": request["task_id"], "outcome": "not-found",
            "discovery_complete": False, "candidate_thread_ids": [], "project_thread_ids": ["unmarked-legacy-root"],
            "unverified_thread_ids": ["unmarked-legacy-root"], "root_identity_scan_complete": False, "project_verified": True,
            "client_verified": True, "verification_ref": "project-thread-scan:partial",
        }
        self.assertEqual(process_project_root_host_result(self.project, request, incomplete_scan)["status"], "ambiguous")
        unsupported = {**ambiguous, "outcome": "unsupported", "reason": "Selected host cannot read thread history"}
        result = process_project_root_host_result(self.project, request, unsupported)
        self.assertEqual(result["status"], "unsupported")
        self.assertIn("cannot read", result["reason"])
        self.assertIsNone(get_project_root_chat(self.project, "codex"))

    def test_pinned_launch_help_and_unavailable_client(self) -> None:
        help_result = self.launcher("--help")
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        self.assertIn("launch", help_result.stdout)
        help_result = self.launcher("launch", "--help")
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        self.assertIn("{copilot,codex,cloud}", help_result.stdout)

        for client, message in (
            ("cloud", "No Cloud provider is configured"),
            ("copilot", "Client is not bound to this project: copilot"),
            ("codex", "Codex adapter is not installed"),
        ):
            with self.subTest(client=client):
                result = self.launcher("launch", client)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(message, result.stderr)

    def test_copilot_delegates_fabric_context_and_memory_to_socrates_only(self) -> None:
        agents = self.release / copilot_project.AGENT_DIRECTORY
        for persona in codex_project.PERSONAS.values():
            with self.subTest(persona=persona):
                text = (agents / f"{persona}.agent.md").read_text(encoding="utf-8")
                adapter = text.split("Canonical role:", 1)[0]
                if persona == "socrates":
                    self.assertIn("project agent-context <project-root> --client copilot", adapter)
                    self.assertIn("specialist's canonical role", adapter)
                    self.assertIn("record it in Fabric memory yourself", adapter)
                else:
                    self.assertNotIn("project agent-context", adapter)
                    self.assertIn("context supplied in its handoff", adapter)
                    self.assertIn("or access Fabric memory directly", adapter)
        aristotle = (agents / "aristotle.agent.md").read_text(encoding="utf-8")
        self.assertIn('tools: ["read", "search"]', aristotle)
        self.assertIn("strict-tools-list: true", aristotle)

    def test_launch_uses_selected_executable_and_preserves_project_state(self) -> None:
        self.apply_adapter()
        preview = copilot_project.copilot_project_preview(self.project)
        copilot_project.install_copilot_project(self.project, expected_preview_sha256=preview["preview_sha256"])
        files = [self.project / ".agent-fabric" / name for name in ("fabric-binding.json", "memory.db")]
        before = [path.read_bytes() for path in files]
        for client in ("codex", "copilot"):
            with self.subTest(client=client):
                binary = self.root / f"{client}.exe"
                with (
                    mock.patch.object(client_launch.shutil, "which", return_value=str(binary)) as which,
                    mock.patch.object(client_launch.subprocess, "run", return_value=mock.Mock(returncode=7)) as run,
                ):
                    self.assertEqual(client_launch.launch_client(self.project, client), 7)
                which.assert_called_once_with(client)
                run.assert_called_once_with([str(binary)], cwd=self.project, check=False)
        self.assertEqual([path.read_bytes() for path in files], before)

    def test_pinned_tool_catalog_resolves_named_project_commands_without_executing(self) -> None:
        profile_path = self.project / ".agent-fabric/profile.json"
        profile = json.loads(profile_path.read_bytes())
        profile["commands"] = {
            "lint": {"family": "python", "command": "python lint_project.py"},
            "test": {"family": "python", "command": "python -m unittest"},
        }
        profile_path.write_text(json.dumps(profile), encoding="utf-8")
        memory = self.project / ".agent-fabric/memory.db"
        before = memory.read_bytes()

        def action(command: str, *args: str) -> subprocess.CompletedProcess:
            return self.launcher("project", command, str(self.project), *args, "--json")

        result = action("tools")
        self.assertEqual(result.returncode, 0, result.stderr)
        catalog = json.loads(result.stdout)
        self.assertEqual(catalog["release"], self.release.name)
        self.assertEqual([entry["name"] for entry in catalog["project_commands"]], ["lint", "test"])
        self.assertTrue(all("command" not in entry for entry in catalog["project_commands"]))

        for name in ("lint", "test"):
            with self.subTest(name=name):
                result = action("command-preview", name)
                self.assertEqual(result.returncode, 0, result.stderr)
                resolved = json.loads(result.stdout)
                self.assertEqual(resolved["name"], name)
                self.assertEqual(resolved["command"], profile["commands"][name]["command"])
        denied = action("command-preview", "not-declared")
        self.assertEqual(denied.returncode, 1, denied.stderr)
        self.assertEqual(json.loads(denied.stdout)["error"]["code"], "undeclared_command")
        self.assertEqual(memory.read_bytes(), before)

    def test_preview_is_separate_stable_and_writes_nothing(self) -> None:
        before = {path.relative_to(self.project).as_posix(): path.read_bytes() for path in self.project.rglob("*") if path.is_file()}
        with (
            mock.patch.object(codex_project.os, "symlink", side_effect=AssertionError("preview link")),
            mock.patch.object(Path, "mkdir", side_effect=AssertionError("preview mkdir")),
            mock.patch.object(distribution, "client_preflight", side_effect=AssertionError("Codex executable")),
        ):
            first = codex_project.codex_project_preview(self.project)
            second = codex_project.codex_project_preview(self.project)
        self.assertEqual(first, second)
        self.assertEqual(len(first["files"]), 9)
        self.assertTrue(all(item["before"] is None for item in first["files"]))
        self.assertEqual(len(first["links"]), 2)
        self.assertEqual(first["desktop_discovery"], "unverified")
        self.assertEqual(first["claim_restore"], "unverified")
        self.assertFalse((self.project / ".codex").exists())
        self.assertFalse((self.project / ".agents").exists())
        after = {path.relative_to(self.project).as_posix(): path.read_bytes() for path in self.project.rglob("*") if path.is_file()}
        self.assertEqual(before, after)

    def test_profiles_are_rendered_once_from_pinned_canonical_data(self) -> None:
        profiles = json.loads((self.release / "core/agent-profiles.json").read_bytes())
        documents = {name: (self.release / "docs/agents" / f"{name}.md").read_bytes() for name in codex_project.PERSONAS.values()}
        expected = codex_project.render_project_agents(profiles, documents)
        self.assertEqual(set(expected), set(codex_project.PERSONAS.values()))
        for profile in profiles["profiles"]:
            name = profile["persona"].lower()
            data = (self.release / codex_project.AGENT_DIRECTORY / f"{name}.toml").read_bytes()
            self.assertEqual(data, expected[name])
        changed = copy.deepcopy(profiles)
        changed["profiles"][4]["purpose"] = "Source-owned updated purpose"
        self.assertIn(b"Source-owned updated purpose", codex_project.render_project_agents(changed, documents)["heracles"])
        with self.assertRaises(ValueError):
            codex_project.render_project_agents([], documents)
        skill = (self.release / codex_project.SKILL_DIRECTORY / "SKILL.md").read_text(encoding="utf-8")
        for text in ("real thread or session ID", "identity surface", "stop", "Root does not execute this claim", "unverified"):
            self.assertIn(text, skill)

    def test_design_overlay_and_rendered_contract(self) -> None:
        overlay = self.project / ".agent-fabric/project-overlay.md"
        overlay.write_text("Common\n<!-- fabric:agent-instructions begin -->\n<!-- fabric:agent design begin -->\nDesign only\n<!-- fabric:agent design end -->\n<!-- fabric:agent dev begin -->\nDev only\n<!-- fabric:agent dev end -->\n<!-- fabric:agent-instructions end -->\n", encoding="utf-8")
        result = self.launcher("project", "agent-context", str(self.project), "--role", "design", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        context = json.loads(result.stdout)
        self.assertEqual(context["agent_instructions"].splitlines(), ["Design only"])
        rendered = (self.release / codex_project.AGENT_DIRECTORY / "daedalus.toml").read_text(encoding="utf-8")
        for phrase in ("mockups", "reusable components", "verify", "--role design"):
            self.assertIn(phrase, rendered)
        self.assertNotIn("Dev only", context["agent_instructions"])

    def test_add_second_client_to_existing_project_binding(self) -> None:
        def launch(command: str, client: str, *args: str) -> subprocess.CompletedProcess:
            return self.launcher("project", command, str(self.project), "--client", client, *args, "--json")

        before = launch("context", "codex")
        self.assertEqual(before.returncode, 0, before.stderr)
        self.assertNotEqual(launch("context", "copilot").returncode, 0)

        state = self.project / ".agent-fabric"
        binding_file = state / "fabric-binding.json"
        memory = state / "memory.db"
        receipt = state / "project-installation.json"
        overlay = state / "project-overlay.md"
        overlay.write_bytes(
            b"Shared\n<!-- fabric:agent-instructions begin -->\n"
            b"<!-- fabric:agent orchestrator begin -->\nSocrates only\n"
            b"<!-- fabric:agent orchestrator end -->\n<!-- fabric:agent-instructions end -->\n",
        )
        original = {path: path.read_bytes() for path in (memory, receipt, overlay)}
        binding = json.loads(binding_file.read_bytes())
        binding.update(schema_version=2, clients=["codex", "copilot"])
        binding_file.write_text(json.dumps(binding), encoding="utf-8")

        contexts = {}
        roles = {}
        for client in ("codex", "copilot"):
            result = launch("context", client)
            self.assertEqual(result.returncode, 0, result.stderr)
            contexts[client] = json.loads(result.stdout)
            result = launch("agent-context", client, "--role", "orchestrator")
            self.assertEqual(result.returncode, 0, result.stderr)
            roles[client] = json.loads(result.stdout)
        self.assertEqual(contexts["copilot"]["client"], "copilot")
        self.assertEqual(contexts["copilot"]["clients"], ["codex", "copilot"])
        self.assertEqual(contexts["copilot"]["release_root"], json.loads(before.stdout)["release_root"])
        self.assertEqual(contexts["copilot"]["project_contracts"], contexts["codex"]["project_contracts"])
        self.assertEqual(roles["copilot"], roles["codex"])
        self.assertEqual(roles["copilot"]["agent_instructions"], "Socrates only\n")
        self.assertNotEqual(launch("context", "claude").returncode, 0)
        self.assertEqual({path: path.read_bytes() for path in original}, original)

        binding["clients"].reverse()
        binding_file.write_text(json.dumps(binding), encoding="utf-8")
        invalid = launch("context", "copilot")
        self.assertNotEqual(invalid.returncode, 0)
        self.assertIn("primary client first", invalid.stderr)

    def test_both_bound_clients_restore_the_same_task_without_taking_ownership(self) -> None:
        task = "shared-restore"
        start_task(self.project, "Shared task", "small-bug", task)
        claim_socrates_chat(self.project, task, "codex-test-chat", client="codex")
        binding_file = self.project / ".agent-fabric/fabric-binding.json"
        binding = json.loads(binding_file.read_bytes())
        binding.update(schema_version=2, clients=["codex", "copilot"])
        binding_file.write_bytes(json.dumps(binding).encode("utf-8"))
        memory = self.project / ".agent-fabric/memory.db"
        before = memory.read_bytes()

        def restore(client: str, *override: str) -> subprocess.CompletedProcess:
            return self.launcher("restore", str(self.project), task, "--request-client", client, *override, "--json")

        codex, copilot = restore("codex"), restore("copilot")
        self.assertEqual(codex.returncode, 0, codex.stderr)
        self.assertEqual(copilot.returncode, 0, copilot.stderr)
        snapshot = json.loads(copilot.stdout)
        self.assertEqual(snapshot["memory"], json.loads(codex.stdout)["memory"])
        self.assertEqual(snapshot["task"]["id"], task)
        self.assertEqual(snapshot["memory"]["socrates_chat"]["thread_id"], "codex-test-chat")
        for request_client, override, expected_client, action in (
            ("copilot", (), "copilot", "offer-explicit-transfer"),
            ("codex", (), "codex", "reopen-exact-socrates-chat"),
            ("copilot", ("--client", "codex"), "codex", "reopen-exact-socrates-chat"),
            ("codex", ("--client", "copilot"), "copilot", "offer-explicit-transfer"),
        ):
            with self.subTest(request_client=request_client, override=override):
                result = restore(request_client, *override)
                self.assertEqual(result.returncode, 0, result.stderr)
                request = json.loads(result.stdout)["socrates_chat_request"]
                self.assertEqual(request["request_client"], request_client)
                self.assertEqual(request["selected_client"], expected_client)
                self.assertEqual(request["action"], action)
                self.assertEqual(request["saved_owner"], {"client": "codex", "thread_id": "codex-test-chat"})
                self.assertNotIn("socrates_activation", request)
                start = self.launcher("start", str(self.project), "--title", "Fresh task", "--type", "small-bug",
                                      "--request-client", request_client, *override, "--json")
                self.assertEqual(start.returncode, 0, start.stderr)
                self.assertEqual(json.loads(start.stdout)["client_selection"]["selected_client"], expected_client)
        self.assertEqual(memory.read_bytes(), before)
        unknown = restore("claude")
        self.assertNotEqual(unknown.returncode, 0)
        self.assertIn("Client is not bound", unknown.stderr)

    def test_copilot_adapter_adds_client_without_replacing_project_files(self) -> None:
        agents = self.project / ".github/agents"
        agents.mkdir(parents=True)
        owner = agents / "watchlist-designer.agent.md"
        owner.write_bytes(b"Owner configuration")
        conflict = agents / "socrates.agent.md"
        conflict.write_bytes(b"Owner's Socrates")
        state = self.project / ".agent-fabric"
        preserved = (state / "memory.db", state / "project-overlay.md", state / "project-installation.json", owner)
        before = {path: path.read_bytes() for path in preserved}

        def action(*args: str) -> subprocess.CompletedProcess:
            return self.launcher("project", "copilot-install", str(self.project), *args, "--json")

        refusal = action("--preview")
        self.assertNotEqual(refusal.returncode, 0)
        self.assertIn("Will not overwrite", refusal.stderr)
        self.assertEqual(conflict.read_bytes(), b"Owner's Socrates")
        conflict.unlink()
        preview = action("--preview")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertFalse(conflict.exists())
        result = action("--apply", "--expected-preview-sha256", json.loads(preview.stdout)["preview_sha256"])
        self.assertEqual(result.returncode, 0, result.stderr)
        record = json.loads(result.stdout)
        self.assertEqual(record["clients"], ["codex", "copilot"])
        self.assertEqual(len(record["files"]), 9)
        self.assertTrue((agents / "daedalus.agent.md").is_file())
        self.assertEqual({path: path.read_bytes() for path in preserved}, before)
        again = action("--apply", "--expected-preview-sha256", record["preview_sha256"])
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(json.loads(again.stdout)["status"], "installed")

    def test_dual_binding_requires_current_chat_for_step_and_delegation(self) -> None:
        task = "shared-writer"
        start_task(self.project, "Shared writer", "small-bug", task)
        claim_socrates_chat(self.project, task, "current-chat")
        binding_file = self.project / ".agent-fabric/fabric-binding.json"
        binding = json.loads(binding_file.read_bytes())
        binding.update(schema_version=2, clients=["codex", "copilot"])
        binding_file.write_bytes(json.dumps(binding).encode("utf-8"))
        before = restore_task(self.project, task)["memory"]

        def run(command: str, *args: str) -> subprocess.CompletedProcess:
            return self.launcher("socrates", command, str(self.project), "--session", task, *args, "--json")

        step = ("--step", "intake", "--status", "done", "--closure-artifact",
                f"docs/specs/active/{task}/tasks.md", "--closure-reason", "Checked intake")
        missing = run("step", *step)
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("--thread-id is required", missing.stderr)
        stale = run("step", *step, "--thread-id", "stale-chat")
        self.assertNotEqual(stale.returncode, 0)
        self.assertIn("current Socrates chat", stale.stderr)
        request = json.dumps({
            "idempotency_key": "shared-writer-explore", "session_id": task,
            "agent": "explore", "task_id": task, "scope_artifact": "tasks.md",
            "input_artifacts": ["tasks.md"], "required_outputs": ["report.md"],
        })
        stale_request = run("submit-request", "--request", request, "--thread-id", "stale-chat")
        self.assertNotEqual(stale_request.returncode, 0)
        self.assertIn("current Socrates chat", stale_request.stderr)
        self.assertEqual(restore_task(self.project, task)["memory"], before)

        current = run("step", *step, "--thread-id", "current-chat")
        self.assertEqual(current.returncode, 0, current.stderr)
        current_request = run("submit-request", "--request", request, "--thread-id", "current-chat")
        self.assertEqual(current_request.returncode, 0, current_request.stderr)
        denied = run("dispatch-request", "--key", "shared-writer-explore", "--thread-id", "stale-chat")
        self.assertNotEqual(denied.returncode, 0)
        allowed = run("dispatch-request", "--key", "shared-writer-explore", "--thread-id", "current-chat")
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertTrue(json.loads(allowed.stdout)["dispatched"])

    def test_dual_binding_rejects_task_trace_writes_from_a_stale_chat(self) -> None:
        task = "shared-trace"
        start_task(self.project, "Shared trace", "small-bug", task)
        claim_socrates_chat(self.project, task, "current-chat")
        binding_file = self.project / ".agent-fabric/fabric-binding.json"
        binding = json.loads(binding_file.read_bytes())
        binding.update(schema_version=2, clients=["codex", "copilot"])
        binding_file.write_bytes(json.dumps(binding).encode("utf-8"))
        harness = self.project / ".agent-fabric/harness"
        choices = (
            ("signals.jsonl", "socrates", "signal", str(self.project), "--task-id", task, "--category", "friction"),
            ("trace.jsonl", "harness", "checkpoint", str(self.project), "--session", task, "--gate", "intake",
             "--evidence", '["task-classification", "task-state"]'),
        )
        for filename, *command in choices:
            with self.subTest(command=command[1]):
                output = harness / filename
                before = output.read_bytes() if output.is_file() else b""
                result = self.launcher(*command, "--thread-id", "stale-chat", "--json")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("current Socrates chat", result.stderr)
                self.assertEqual(output.read_bytes() if output.is_file() else b"", before)
                result = self.launcher(*command, "--thread-id", "current-chat", "--json")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(len(output.read_bytes().splitlines()), len(before.splitlines()) + 1)

    def test_two_bound_clients_progress_independent_tasks_concurrently(self) -> None:
        owners = (("codex", "codex-task", "codex-test-chat"), ("copilot", "copilot-task", "copilot-test-chat"))
        for _, task, _ in owners:
            start_task(self.project, task, "small-bug", task)
        binding_file = self.project / ".agent-fabric/fabric-binding.json"
        binding = json.loads(binding_file.read_bytes())
        binding.update(schema_version=2, clients=["codex", "copilot"])
        binding_file.write_bytes(json.dumps(binding).encode("utf-8"))

        def claim(owner: tuple[str, str, str]) -> subprocess.CompletedProcess:
            client, task, chat = owner
            return self.launcher(
                "socrates", "claim", str(self.project), "--session", task, "--thread-id", chat, "--client", client, "--json",
            )

        def close_intake(task: str, chat: str) -> subprocess.CompletedProcess:
            return self.launcher(
                "socrates", "step", str(self.project), "--session", task, "--thread-id", chat,
                "--step", "intake", "--status", "done", "--closure-artifact",
                f"docs/specs/active/{task}/tasks.md", "--closure-reason", "Checked intake", "--json",
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            for result in pool.map(claim, owners):
                self.assertEqual(result.returncode, 0, result.stderr)
            rejected = [pool.submit(close_intake, owners[index][1], owners[1 - index][2]) for index in range(2)]
            for future in rejected:
                result = future.result()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("current Socrates chat", result.stderr)
            accepted = [pool.submit(close_intake, task, chat) for _, task, chat in owners]
            for future in accepted:
                result = future.result()
                self.assertEqual(result.returncode, 0, result.stderr)

        for client, task, chat in owners:
            result = self.launcher("restore", str(self.project), task, "--client", client, "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            memory = json.loads(result.stdout)["memory"]
            self.assertEqual(memory["socrates_chat"]["thread_id"], chat)
            self.assertEqual(memory["socrates_chat"]["client"], client)
            self.assertEqual(memory["lifecycle"]["next_action"], "evidence")

    def test_task_handoff_preserves_progress_and_fences_the_previous_chat(self) -> None:
        task = "shared-handoff"
        start_task(self.project, "Shared handoff", "small-bug", task)
        claim_socrates_chat(self.project, task, "codex-test-chat", client="codex")
        artifact = f"docs/specs/active/{task}/tasks.md"
        transition_step(self.project, task, "intake", "done", artifact, "Checked intake", thread_id="codex-test-chat")
        binding_file = self.project / ".agent-fabric/fabric-binding.json"
        binding = json.loads(binding_file.read_bytes())
        binding.update(schema_version=2, clients=["codex", "copilot"])
        binding_file.write_bytes(json.dumps(binding).encode("utf-8"))
        before = restore_task(self.project, task)["memory"]
        def exported_adapter() -> str | None:
            with closing(sqlite3.connect(self.project / ".agent-fabric/memory.db")) as connection:
                return collect(connection, {task: f"docs/specs/active/{task}"})["lifecycle"][0]["adapter"]

        self.assertEqual(exported_adapter(), "codex")
        command = ("socrates", "transfer", str(self.project), "--session", task,
                   "--from-thread-id", "codex-test-chat", "--to-thread-id", "copilot-test-chat",
                   "--to-client", "copilot", "--json")
        probe = self.launcher(*command)
        self.assertEqual(probe.returncode, 0, probe.stderr)
        preview = json.loads(probe.stdout)
        denied = self.launcher(*command, "--apply")
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn("interactive owner confirmation", denied.stderr)
        self.assertEqual(restore_task(self.project, task)["memory"], before)

        changed_action = {**preview, "next_action": "intake"}
        args = (self.project, task, "codex-test-chat", "copilot-test-chat", "copilot")
        with self.assertRaisesRegex(ValueError, "fresh preview"):
            transfer_socrates_chat(*args, expected=changed_action)
        def decision(current, *, reference="copilot:root-chat#transfer-message", action="approve"):
            return ("--apply", "--decision", action, "--decision-reference", reference,
                    "--reviewed-preview-sha256", current["preview_sha256"], "--previewed-at", str(current["previewed_at"]))

        prerequisites = ("--source-quiescent", "--destination-verified")
        spec = self.project / "docs/specs/active" / task / "spec.md"
        original_spec = spec.read_bytes() if spec.exists() else None
        spec.write_bytes(b"Changed after transfer preview")
        stale = self.launcher(*command, *decision(preview), *prerequisites)
        self.assertNotEqual(stale.returncode, 0)
        self.assertIn("fresh preview", stale.stderr)
        self.assertEqual(restore_task(self.project, task)["memory"], before)
        if original_spec is None:
            spec.unlink()
        else:
            spec.write_bytes(original_spec)
        for flags in (
            (*decision(preview, action="deny"), *prerequisites),
            (*decision(preview), "--source-quiescent"),
            (*decision(preview), "--destination-verified"),
            (*decision({**preview, "previewed_at": preview["previewed_at"] - 901}), *prerequisites),
            (*decision({**preview, "preview_sha256": "0" * 64}), *prerequisites),
        ):
            rejected = self.launcher(*command, *flags)
            self.assertNotEqual(rejected.returncode, 0)
            self.assertEqual(restore_task(self.project, task)["memory"], before)

        accepted = self.launcher(*command, *decision(preview), *prerequisites)
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.assertEqual(exported_adapter(), "copilot")
        after = restore_task(self.project, task)["memory"]
        self.assertEqual(after["lifecycle"], before["lifecycle"])
        self.assertEqual(after["steps"], before["steps"])
        self.assertEqual(after["socrates_chat"]["client"], "copilot")
        self.assertEqual(after["records"][-1]["evidence"]["old_thread_id"], "codex-test-chat")
        self.assertEqual(after["records"][-1]["kind"], "socrates-chat-transferred")
        self.assertEqual(after["records"][-1]["evidence"]["preview_sha256"], preview["preview_sha256"])
        self.assertEqual(after["records"][-1]["evidence"]["decision_reference"], "copilot:root-chat#transfer-message")
        self.assertEqual(observe_tasks(self.project, [task])["tasks"][0]["client"], "copilot")
        with self.assertRaisesRegex(ValueError, "dedicated claim or transfer"):
            record(self.project, task, "socrates-chat-transferred", "orchestrator", "Forged handoff", {})
        with self.assertRaisesRegex(PermissionError, "current Socrates chat"):
            transition_step(self.project, task, "evidence", "done", artifact, "Old write", thread_id="codex-test-chat")
        with self.assertRaisesRegex(ValueError, "fresh session"):
            transfer_socrates_chat(self.project, task, "copilot-test-chat", "codex-test-chat", "codex")
        transition_step(self.project, task, "evidence", "done", artifact, "New write", thread_id="copilot-test-chat")
        self.assertEqual(restore_task(self.project, task)["memory"]["lifecycle"]["next_action"], "implementation")

        reverse_args = (self.project, task, "copilot-test-chat", "fresh-codex-test-chat", "codex")
        reverse_preview = transfer_socrates_chat(*reverse_args)
        reverse = ("socrates", "transfer", str(self.project), "--session", task,
                   "--from-thread-id", "copilot-test-chat", "--to-thread-id", "fresh-codex-test-chat",
                   "--to-client", "codex", "--json")
        replay = self.launcher(*reverse, *decision(reverse_preview), *prerequisites)
        self.assertNotEqual(replay.returncode, 0)
        self.assertIn("decision reference has already been used", replay.stderr)
        transfer_socrates_chat(*reverse_args, expected=reverse_preview)
        reverse_state = restore_task(self.project, task)["memory"]
        self.assertEqual(reverse_state["socrates_chat"]["client"], "codex")
        self.assertEqual(reverse_state["lifecycle"]["next_action"], "implementation")
        self.assertEqual(reverse_state["records"][-1]["evidence"]["old_client"], "copilot")

    def test_single_client_transfer_supports_same_client_and_verified_legacy_source(self) -> None:
        same_task = "same-client-transfer"
        start_task(self.project, "Same client transfer", "small-bug", same_task)
        claim_socrates_chat(self.project, same_task, "same-source-codex", client="codex")
        same_before = restore_task(self.project, same_task)["memory"]
        with self.assertRaisesRegex(ValueError, "destination client is not bound"):
            transfer_socrates_chat(self.project, same_task, "same-source-codex", "unbound-copilot-chat", "copilot")
        same_preview = transfer_socrates_chat(
            self.project, same_task, "same-source-codex", "same-destination-codex", "codex",
        )
        self.assertEqual(same_preview["old_client"], "codex")
        self.assertIsNone(same_preview["source_client_verification"])
        same_result = transfer_socrates_chat(
            self.project, same_task, "same-source-codex", "same-destination-codex", "codex",
            reviewed_preview_sha256=same_preview["preview_sha256"], previewed_at=same_preview["previewed_at"],
            decision="approve", decision_reference="owner:chat#same-client-transfer",
            source_quiescent=True, destination_verified=True,
        )
        self.assertTrue(same_result["transferred"])
        same_after = restore_task(self.project, same_task)["memory"]
        self.assertEqual(same_after["socrates_chat"]["client"], "codex")
        self.assertEqual(same_after["lifecycle"], same_before["lifecycle"])
        self.assertEqual(same_after["steps"], same_before["steps"])

        legacy_task = "legacy-client-transfer"
        start_task(self.project, "Legacy client transfer", "small-bug", legacy_task)
        claim_socrates_chat(self.project, legacy_task, "legacy-source-codex")
        source_evidence = {"client": "codex", "reference": "codex:thread-read#legacy-owner"}
        with self.assertRaisesRegex(ValueError, "explicitly verified"):
            transfer_socrates_chat(
                self.project, legacy_task, "legacy-source-codex", "legacy-destination-codex", "codex",
            )
        with self.assertRaisesRegex(ValueError, "destination client"):
            transfer_socrates_chat(
                self.project, legacy_task, "legacy-source-codex", "legacy-destination-copilot", "copilot",
                source_client_verification={"client": "copilot", "reference": "copilot:thread-read#wrong-source"},
            )
        legacy_preview = transfer_socrates_chat(
            self.project, legacy_task, "legacy-source-codex", "legacy-destination-codex", "codex",
            source_client_verification=source_evidence,
        )
        self.assertEqual(legacy_preview["verified_old_client"], "codex")
        self.assertEqual(legacy_preview["source_client_verification"], source_evidence)
        with self.assertRaisesRegex(ValueError, "fresh preview"):
            transfer_socrates_chat(
                self.project, legacy_task, "legacy-source-codex", "legacy-destination-codex", "codex",
                reviewed_preview_sha256=legacy_preview["preview_sha256"], previewed_at=legacy_preview["previewed_at"],
                decision="approve", decision_reference="owner:chat#legacy-client-transfer",
                source_quiescent=True, destination_verified=True,
                source_client_verification={"client": "codex", "reference": "codex:thread-read#changed-source"},
            )
        legacy_result = transfer_socrates_chat(
            self.project, legacy_task, "legacy-source-codex", "legacy-destination-codex", "codex",
            reviewed_preview_sha256=legacy_preview["preview_sha256"], previewed_at=legacy_preview["previewed_at"],
            decision="approve", decision_reference="owner:chat#legacy-client-transfer",
            source_quiescent=True, destination_verified=True, source_client_verification=source_evidence,
        )
        self.assertTrue(legacy_result["transferred"])
        evidence = restore_task(self.project, legacy_task)["memory"]["records"][-1]["evidence"]
        self.assertIsNone(evidence["old_client"])
        self.assertEqual(evidence["verified_old_client"], "codex")
        self.assertEqual(evidence["source_client_verification"], source_evidence)

    def test_legacy_receipt_validation(self) -> None:
        preview = codex_project.codex_project_preview(self.project)
        record = {key: preview[key] for key in ("schema_version", "mode", "client", "project_root", "fabric_release", "release_manifest_sha256", "format_revision", "preview_sha256", "directories", "links", "desktop_discovery", "claim_restore")}
        record["files"] = [{"path": item["path"], "sha256": item["sha256"]} for item in preview["files"] if not item["path"].endswith("daedalus.toml")]
        codex_project.validate_codex_project_installation(record)
        record["files"].pop()
        with self.assertRaises(ValueError):
            codex_project.validate_codex_project_installation(record)

    def test_design_delegation_contract(self) -> None:
        from ai_agent_fabric.memory import _valid_request
        request = {"idempotency_key": "design-request", "session_id": "ui-task", "agent": "design", "task_id": "ui-task", "scope_artifact": "spec.md", "input_artifacts": ["spec.md"], "required_outputs": ["mockup.md"]}
        self.assertTrue(_valid_request(request))
        if jsonschema:
            schema = json.loads((SOURCE / "schemas/delegation-request.schema.json").read_text(encoding="utf-8"))
            jsonschema.validate(request, schema)
        request["agent"] = "invented"
        self.assertFalse(_valid_request(request))
        if jsonschema:
            with self.assertRaises(jsonschema.ValidationError):
                jsonschema.validate(request, schema)

    @unittest.skipIf(tomllib is None, "TOML parsing requires Python 3.11+ or the optional tomli test dependency")
    def test_all_generated_personas_parse_as_standalone_agent_toml(self) -> None:
        profiles = json.loads((self.release / "core/agent-profiles.json").read_bytes())
        for profile in profiles["profiles"]:
            name = profile["persona"].lower()
            with self.subTest(persona=name):
                parsed = tomllib.loads((self.release / codex_project.AGENT_DIRECTORY / f"{name}.toml").read_text(encoding="utf-8"))
                self.assertEqual(set(parsed), {"name", "description", "developer_instructions"})
                self.assertEqual(parsed["name"], name)
                self.assertEqual(parsed["description"], profile["purpose"])
                self.assertIn(json.dumps(profile, ensure_ascii=False, sort_keys=True), parsed["developer_instructions"])
                self.assertIn((self.release / "docs/agents" / f"{name}.md").read_text(encoding="utf-8"), parsed["developer_instructions"])
                self.assertIn("Native subagents are not Socrates chats", parsed["developer_instructions"])

    def test_apply_installs_only_relative_native_links_and_owned_receipt(self) -> None:
        global_root = self.root / "user"
        global_root.mkdir()
        sentinel = global_root / "owner-config"
        sentinel.write_bytes(b"untouched")
        native = self.project / "AGENTS.md"
        native.write_bytes(b"owner project instructions")
        runtime_receipt = (self.project / ".agent-fabric/project-installation.json").read_bytes()
        database = (self.project / ".agent-fabric/memory.db").read_bytes()
        manifest_before = (self.release / "release-manifest.json").read_bytes()
        with (
            mock.patch.dict(os.environ, {"HOME": str(global_root), "AI_AGENT_FABRIC_HOME": str(global_root)}),
            mock.patch.object(distribution, "enable_client", side_effect=AssertionError("global client")),
            mock.patch.object(codex_project, "render_project_agents", side_effect=AssertionError("late renderer")),
        ):
            result = self.apply_adapter()
        self.assertEqual(result["file_installation"], "installed")
        self.assertEqual(result["links_observed"], 2)
        for name in codex_project.PERSONAS.values():
            profile = self.project / ".codex/agents" / f"{name}.toml"
            self.assertFalse(profile.is_symlink())
            self.assertEqual(
                profile.read_bytes(),
                (self.release / codex_project.AGENT_DIRECTORY / profile.name).read_bytes(),
            )
        self.assertEqual(result["desktop_discovery"], "unverified")
        self.assertEqual(result["claim_restore"], "unverified")
        for link in result["links"]:
            destination = self.project / link["path"]
            self.assertTrue(destination.is_symlink())
            self.assertEqual(os.readlink(destination).replace("\\", "/"), link["target"])
            self.assertFalse(Path(link["target"]).is_absolute())
            self.assertTrue(destination.resolve().is_relative_to(self.release))
        record = json.loads((self.project / codex_project.RECEIPT).read_bytes())
        codex_project.validate_codex_project_installation(record)
        self.assertFalse((self.project / codex_project.PENDING).exists())
        self.assertEqual((self.project / ".agent-fabric/project-installation.json").read_bytes(), runtime_receipt)
        self.assertEqual((self.project / ".agent-fabric/memory.db").read_bytes(), database)
        self.assertEqual((self.release / "release-manifest.json").read_bytes(), manifest_before)
        self.assertEqual(native.read_bytes(), b"owner project instructions")
        self.assertEqual(list(global_root.iterdir()), [sentinel])
        self.assertFalse((self.project / ".codex/config.toml").exists())
        self.assertFalse((self.project / ".codex/AGENTS.md").exists())
        report = distribution.project_context(self.project)
        self.assertEqual(report["client_activation"], "none")
        self.assertEqual(report["project_adapter"]["file_installation"], "installed")
        self.assertEqual(report["project_adapter"]["desktop_discovery"], "unverified")
        with self.assertRaises(FileExistsError):
            codex_project.codex_project_preview(self.project)

    def test_existing_codex_state_is_never_overwritten_or_merged(self) -> None:
        codex = self.project / ".codex"
        codex.mkdir()
        for name in ("config.toml", "AGENTS.md", "instructions.md"):
            (codex / name).write_bytes(b"owner")
        (codex / "agents").mkdir()
        preview = codex_project.codex_project_preview(self.project)
        self.assertTrue(all(item["before"] is None for item in preview["files"]))
        self.assertEqual((codex / "config.toml").read_bytes(), b"owner")
        self.assertFalse((self.project / codex_project.PENDING).exists())

    def test_existing_other_skills_are_preserved_but_entry_collision_blocks(self) -> None:
        skills = self.project / ".agents/skills"
        skills.mkdir(parents=True)
        other = skills / "owner-skill"
        other.mkdir()
        (other / "SKILL.md").write_bytes(b"owner skill")
        preview = codex_project.codex_project_preview(self.project)
        self.assertNotIn(".agents", preview["directories"])
        entry = skills / "agent-fabric-project"
        entry.mkdir()
        with self.assertRaises(FileExistsError):
            codex_project.install_codex_project(self.project, expected_preview_sha256=preview["preview_sha256"])
        self.assertEqual((other / "SKILL.md").read_bytes(), b"owner skill")
        entry.rmdir()
        self.apply_adapter()
        self.assertEqual((other / "SKILL.md").read_bytes(), b"owner skill")

    def test_stale_digest_and_case_alias_fail_before_any_write(self) -> None:
        preview = codex_project.codex_project_preview(self.project)
        with self.assertRaisesRegex(ValueError, "digest"):
            codex_project.install_codex_project(self.project, expected_preview_sha256="0" * 64)
        self.assertFalse((self.project / codex_project.PENDING).exists())
        (self.project / ".agents").mkdir()
        with self.assertRaisesRegex(ValueError, "digest"):
            codex_project.install_codex_project(self.project, expected_preview_sha256=preview["preview_sha256"])
        (self.project / ".Codex").mkdir()
        with self.assertRaises((ValueError, FileExistsError)):
            codex_project.codex_project_preview(self.project)
        self.assertFalse((self.project / codex_project.PENDING).exists())

    def test_linked_parents_and_traversal_are_rejected(self) -> None:
        external = self.root / "external"
        external.mkdir()
        (self.project / ".agents").symlink_to(external, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "Links"):
            codex_project.codex_project_preview(self.project)
        self.assertEqual(list(external.iterdir()), [])
        with self.assertRaises(ValueError):
            codex_project.codex_project_preview(str(self.project / ".." / self.project.name))

    def test_native_link_denial_is_precise_and_leaves_pending_ownership(self) -> None:
        preview = codex_project.codex_project_preview(self.project)
        with mock.patch.object(codex_project.os, "symlink", side_effect=PermissionError("native links unavailable")):
            with self.assertRaisesRegex(OSError, "native links unavailable"):
                codex_project.install_codex_project(self.project, expected_preview_sha256=preview["preview_sha256"])
        self.assertTrue((self.project / codex_project.PENDING).is_file())
        self.assertFalse((self.project / codex_project.RECEIPT).exists())
        self.assertTrue((self.project / ".codex/agents").is_dir())
        self.assertEqual(codex_project.codex_project_status(self.project)["file_installation"], "incomplete")
        with self.assertRaises(FileExistsError):
            codex_project.codex_project_preview(self.project)

    def test_unobservable_or_replaced_links_never_claim_app_discovery(self) -> None:
        self.apply_adapter()
        link = self.project / ".agents/skills/agent-fabric-project"
        if os.name == "nt":
            link.rmdir()
        else:
            link.unlink()
        link.mkdir()
        status = codex_project.codex_project_status(self.project)
        self.assertEqual(status["file_installation"], "invalid")
        self.assertIn("not a copy or junction", status["error"])
        self.assertEqual(status["desktop_discovery"], "unverified")
        self.assertEqual(status["claim_restore"], "unverified")
        self.assertEqual(distribution.project_status(self.project)["status"], "bound")

    def test_unmanaged_config_after_install_is_reported_without_replacement(self) -> None:
        self.apply_adapter()
        config = self.project / ".codex/config.toml"
        config.write_bytes(b"owner changes")
        status = codex_project.codex_project_status(self.project)
        self.assertEqual(status["file_installation"], "installed")
        self.assertEqual(config.read_bytes(), b"owner changes")

    def test_failed_link_observation_during_apply_reports_incomplete(self) -> None:
        preview = codex_project.codex_project_preview(self.project)
        with mock.patch.object(codex_project.os, "readlink", return_value="../../outside"):
            with self.assertRaisesRegex(OSError, "Codex install incomplete"):
                codex_project.install_codex_project(self.project, expected_preview_sha256=preview["preview_sha256"])
        self.assertEqual(codex_project.codex_project_status(self.project)["file_installation"], "incomplete")

    def test_installation_does_not_claim_or_restore_a_socrates_chat(self) -> None:
        started = start_task(self.project, "Transfer boundary", "small-bug", "transfer-boundary")
        before = restore_task(self.project, started["task_id"])
        self.apply_adapter()
        after = restore_task(self.project, started["task_id"])
        self.assertEqual(before, after)
        self.assertEqual(after["memory"]["socrates_chat"]["status"], "awaiting-claim")
        with self.assertRaisesRegex(PermissionError, "claimed separate Socrates chat"):
            transition_step(self.project, started["task_id"], "intake", "in-progress")

    def test_receipt_rejects_foreign_paths_and_fictitious_verified_claims(self) -> None:
        self.apply_adapter()
        record = json.loads((self.project / codex_project.RECEIPT).read_bytes())
        for field, value in (
            ("desktop_discovery", "verified"), ("claim_restore", "verified"),
            ("directories", ["../../outside"]), ("links", []), ("schema_version", True),
            ("unknown", True), ("fabric_release", ".."),
        ):
            candidate = {**record, field: value}
            with self.subTest(field=field):
                with self.assertRaises(ValueError):
                    codex_project.validate_codex_project_installation(candidate)

    @unittest.skipIf(jsonschema is None, "JSON Schema checks require the optional jsonschema test dependency")
    def test_ownership_schema_accepts_receipt_and_rejects_unsafe_shapes(self) -> None:
        schema = json.loads((SOURCE / "schemas/codex-project-installation.schema.json").read_bytes())
        validator_type = getattr(jsonschema, "Draft202012Validator", None)
        if validator_type is None:
            # В jsonschema 3.x доступны только общие с Draft 7 keywords этой схемы.
            # Меняем dialect лишь в тестовой копии: это не проверка meta-schema 2020-12.
            validator_type = jsonschema.Draft7Validator
            schema = {**schema, "$schema": validator_type.META_SCHEMA["$id"]}
        validator_type.check_schema(schema)
        validator = validator_type(schema)
        self.apply_adapter()
        record = json.loads((self.project / codex_project.RECEIPT).read_bytes())
        validator.validate(record)
        for field, value in (("desktop_discovery", "verified"), ("claim_restore", "verified"), ("directories", ["../../outside"]), ("unknown", True)):
            with self.subTest(field=field):
                with self.assertRaises(jsonschema.ValidationError):
                    validator.validate({**record, field: value})
        bad = copy.deepcopy(record)
        bad["links"][0]["target"] = "/outside"
        with self.assertRaises(jsonschema.ValidationError):
            validator.validate(bad)
        for version in (".", "..", "CON", "con.1", "1.2.", "1.2\n", "a/b", "a\\b"):
            with self.subTest(version=version):
                with self.assertRaises(jsonschema.ValidationError):
                    validator.validate({**record, "fabric_release": version})
                with self.assertRaises(ValueError):
                    codex_project.validate_codex_project_installation({**record, "fabric_release": version})
                bad = copy.deepcopy(record)
                bad["links"] = codex_project._links(version)
                with self.assertRaises(jsonschema.ValidationError):
                    validator.validate(bad)

    def test_scoped_cli_preview_apply_status_and_wrong_project_restriction(self) -> None:
        target = str(self.project)
        preview = self.launcher("project", "codex-install", target, "--preview", "--json")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        digest = json.loads(preview.stdout)["preview_sha256"]
        missing_digest = self.launcher("project", "codex-install", target, "--apply")
        self.assertNotEqual(missing_digest.returncode, 0)
        applied = self.launcher("project", "codex-install", target, "--apply", "--expected-preview-sha256", digest, "--json")
        self.assertEqual(applied.returncode, 0, applied.stderr)
        status = self.launcher("project", "codex-status", target, "--json")
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertEqual(json.loads(status.stdout)["file_installation"], "installed")
        other = self.root / "other"
        other.mkdir()
        refused = self.launcher("project", "codex-install", str(other), "--preview")
        self.assertNotEqual(refused.returncode, 0)
        self.assertEqual(list(other.iterdir()), [])
