---
name: agent-fabric-project
description: Enter or restore this project's pinned Fabric workflow, with explicit transfer to a separate real Socrates chat. Never substitutes native subagents or invents chat identity.
---

# Project-local Fabric entry

Run only from the verified project root. Use the pinned local launcher, not a global
Fabric command, plugin, service, or client configuration:

```bash
python -I -S -B .agent-fabric/runtime/bin/ai-agent-fabric.py project context <project-root> --json
python -I -S -B .agent-fabric/runtime/bin/ai-agent-fabric.py project codex-status <project-root> --json
python -I -S -B .agent-fabric/runtime/bin/ai-agent-fabric.py work <project-root> --json
```

For an explicit New Product request, load the pinned `skills/new-product/SKILL.md`
from the release in the returned context and follow its discovery entry.

Read the returned pinned contracts. For a Codex binding, Root runs the pinned
launcher `project agent-context <project-root> --role orchestrator --json` and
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

1. Use a supported client tool to create a separate **real Desktop project chat**
   when the owner has authorized it, or reopen the exact bound chat. If unavailable,
   report the actual required owner action. Do not silently use the current
   Root chat, another task's chat, or a native role/subagent named `socrates`.
2. Transfer the exact task id, pinned project context, applicable
   `docs/agents/socrates.md`, task package and returned activation packet to that
   separate chat. Use the docs path inside the release returned by `project context`.
3. Obtain that chat's **real Desktop thread ID from an actually available client
   identity surface**. Never invent an ID, use a title/agent label as identity,
   guess a conversation URL, or call a nonexistent `create_thread`/reopen API.
4. Only that separate chat, after verifying the transfer and its actual identity,
   may execute the existing `socrates claim` with the task id and real thread ID.
   Root does not execute this claim on the chat's behalf. On restore, preserve the
   durable binding and completed steps; never rebind to a different chat. After
   claim, and before task work, Socrates runs the pinned launcher `project
   agent-context <project-root> --role orchestrator --json`. Transfer this
   requirement to the real task chat. On error stop; on success report the role
   and overlay digest without disclosing text. Apply common and role instructions
   only subject to higher-priority client and Fabric contracts.
5. If identity, creation, or exact reopening is unavailable, **stop**. Report the
   limitation and leave the task awaiting its real Socrates chat. Do not fabricate
   activation or continue implementation in Root.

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
