---
name: agent-fabric-project
description: Enter or restore this project's pinned Fabric workflow, with explicit transfer to a separate real Socrates chat. Never substitutes native subagents or invents chat identity.
---

# Project-local Fabric entry

Run only from the verified project root. Use the pinned local launcher, not a global
Fabric command, plugin, service, or client configuration. Verify the client hosting
the current request from the visible host, not project markers or saved bindings:

```bash
python -I -S -B .agent-fabric/runtime/bin/ai-agent-fabric.py project context <project-root> --client <actual-client> --json
python -I -S -B .agent-fabric/runtime/bin/ai-agent-fabric.py work <project-root> --json
```

For an explicit New Product request, load the pinned `skills/new-product/SKILL.md`
from the release in the returned context and follow its discovery entry.

## Project Root host routing

After creating a task package with `start --apply`, Root must route the task
before handing it to a Socrates chat. Run `root-chat request` for the exact task
and selected bound client, perform the returned host operation through the
supported client tools below, and pass each exact JSON request/result pair to
`root-chat result`. Continue only while the result requests the next host step.
Stop and report `unsupported` or `ambiguous` without creating a replacement
Root. Do not report delivery until the final host readback acknowledges the
exact task in the verified Root thread. The same process applies when a restored
task must be handed back through Root.

The Fabric launcher emits a `root-chat request` and validates a `root-chat result`.
It cannot call Desktop chat APIs itself. The current Codex host can perform the
request with these concrete operations:

1. Resolve the exact local project path using Codex `list_projects` and retain its
   actual project ID. Do not match a project by display title.
2. Inventory Codex `list_threads` with `mode="history"`, the actual `hostId`, and
   `archived=false`, then repeat with `archived=true`. Follow each returned
   `nextCursor` exactly until it is null. Filter results by the exact project ID.
   The default recent list, a single page, or the active-only history is not a
   complete inventory. Read every project thread by its actual ID with
   `read_thread`. Match the exact `root_marker` supplied by Fabric, and verify
   project membership, client, and thread identity from the host data.
3. If the recorded thread ID is present, verify that exact thread. If several Root
   candidates remain, or any existing candidate cannot be classified, return an
   ambiguous result. If the saved thread cannot be read, do not create a replacement.
4. Create with `create_thread` in the verified project only after both active and
   archived history scans have reached `nextCursor=null`, all project threads have
   been classified, and the inventory proves no existing Root and no unverified
   candidate.
   Include the supplied marker in the creation prompt, then read the new thread back.
5. Send the exact task to the verified thread with `send_message_to_thread`, then
   use `read_thread` to confirm that the task reached the thread and was acknowledged.
   Return the exact request, project, client, task, thread, identity-verification,
   and receipt fields required by `root-chat result`.

Never select a Root by title or recency. A marker-only search is insufficient to
prove absence because a legacy Root may not contain the marker. If either history
scan is unavailable, pagination is incomplete, or any project thread cannot be
classified, return ambiguous or unsupported and do not create. In this host
session, equivalent project-scoped list/create/read/send
operations are not verified for Copilot or Claude. Return unsupported for those
clients unless a documented client adapter is available. The pinned runtime must
not claim that it can invoke any host API.

Read the returned pinned contracts. In either Codex or Copilot Root, pass
`--request-client <actual-client>` to `start` and `restore`.
Pass `--client <bound-client>` only for an explicit owner override. Check the
returned `socrates_chat_request`: `selected_client` is distinct from `saved_owner`.
For a Codex request, Root may check `project codex-status` and runs the pinned
launcher `project agent-context <project-root> --client codex --role orchestrator --json` and
applies its common instructions at entry under higher-priority contracts. Root
does not apply the orchestrator-only section: it is for the claimed Socrates chat.
On lookup failure or ambiguous overlay, stop and report the error before task work.
Root handles entry, recovery and observation: it cannot claim, plan, implement, delegate to specialists, or write durable
task memory. Use the existing read-only task picker/restore command to select an
existing task, or preview a new task with `start` and apply only after explicit
owner authorization.

`start --apply` creates a pending claim, not a running Socrates. `restore` returns
the durable task id, state and existing chat binding; it does not reopen a chat.
Root remains the owner's contact and monitors all delegated tasks through supported
client observation and read-only `observe` snapshots. Follow the bounded protocol in
`docs/workflow.md#root-observation-and-communication` from the pinned release;
report missing client capabilities and do not promise delivery without an observer.

## Explicit transfer

1. Use a supported client capability to create a separate **real project chat**
   in the selected client when the owner has authorized it. For a saved owner in
   that client, reopen only the exact saved chat. If the selected client differs,
   offer the explicit operator-attested `socrates transfer` described in the pinned
   `docs/cli.md`; restore itself does not authorize transfer. If unavailable,
   report the actual required owner action. Do not silently use the current
   Root chat, another task's chat, or a native role/subagent named `socrates`.
2. Transfer the exact task id, pinned project context, applicable
   `docs/agents/socrates.md`, task package and returned activation packet to that
   separate chat. Use the docs path inside the release returned by `project context`.
3. Obtain that chat's **real thread or session ID from an actually available client
   identity surface**. Never invent an ID, use a title/agent label as identity,
   guess a conversation URL, or call a nonexistent `create_thread`/reopen API.
4. Only that separate chat, after verifying the transfer and its actual identity,
   may execute the existing `socrates claim` with the task id and real thread ID.
   Root does not execute this claim on the chat's behalf. On restore, preserve the
   durable binding and completed steps; never rebind except by a separately
   approved explicit transfer. After
   claim, and before task work, Socrates runs the pinned launcher `project
   agent-context <project-root> --role orchestrator --json`. Transfer this
   requirement to the real task chat. On error stop; on success report the role
   and overlay digest without disclosing text. Apply common and role instructions
   only subject to higher-priority client and Fabric contracts.
5. If identity, creation, or exact reopening is unavailable, **stop**. Report the
   limitation and leave the task awaiting its real Socrates chat. Do not fabricate
   activation or continue implementation in Root.

## Plan decisions

In either Root client, present the exact `spec approve <project> <task> --preview
--json` and Kepler-reviewed plan. A short explicit reply such as “Approve this plan”
is sufficient when it refers unambiguously to that preview. On explicit approval,
use `spec attest-chat-approval` with the preview's `--reviewed-kepler-sha256` and
the actual `--chat-reference`, not a copied transcript. For an explicit task-scoped
delegation, use `spec attest-root-delegation` with the actual source chats. Only
after Root makes its own decision for the exact preview use `spec attest-root-approval`
with the current grant ID, digest and Root source chat. These are attestations, not
authenticated identities. Denial, ambiguity, a changed preview, or an invalid grant
does not authorize approval. Recheck `spec readiness`; approval does not authorize
chat transfer, updater maintenance, or Publish.

Specialist native agents remain bounded specialists delegated by the claimed Socrates
chat. The Socrates persona TOML is an instruction companion, not an automatic
Desktop-chat creation mechanism or permission for a native subagent to claim a task.

For a requested project-only change to an agent's behavior, route the work through
the authorized task workflow to that role's section in the project overlay. The
owner or authorized executor edits the section, preserving other content; Root does
not implement task work. Global agent improvements belong in Fabric sources, not the
installed persona or common profiles. Each specialist reads its own context using
the pinned launcher and its canonical role; a handoff or file path alone does not
prove delivery. See the overlay format in `docs/project-profile.md` in the release.

File installation and filesystem link observation are not proof of app discovery.
Desktop discovery and claim/restore remain **unverified** until the owner tests them
on the actual Desktop installation. Report missing/hidden links exactly; do not
silently replace them with copied files, junctions, global configuration or elevation.
