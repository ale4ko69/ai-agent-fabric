# AI Agent Fabric

<img src="docs/images/project-logo.png" alt="AI Agent Fabric logo" width="160">

Portable, project-local infrastructure for AI-agent teams. It provides a versioned
user-level or explicitly project-only runtime with shared roles, durable task state, bounded delegation, and
evidence-based workflow gates. Every target repository binds to one Fabric release and
keeps its own profile, tasks, memory, Harness data, and integration settings.

Fabric is not a global project database or a replacement for a team's tracker. One
project never reads another project's task state, memory, or retrospective signals.

## Why use Fabric?

- **Resume work with evidence:** project-local task packages and memory retain the
  plan, decisions, specialist results and recovery state.
- **Coordinate a bounded team:** Socrates orchestrates defined roles with
  independent planning, challenge, implementation and review responsibilities.
- **Keep projects separate:** each project pins a release and keeps its own profile,
  tasks, Harness signals and credentials outside the shared runtime.
- **Inspect changes before applying them:** versioned installation, project binding,
  client delivery and updates have explicit previews and recovery paths.
- **Work across supported clients:** local Codex, Copilot CLI and Claude Code use
  client-specific adapters and the same portable project contracts.

## Quick start

### Project-only runtime (no client activation)

From the reviewed, trusted source checkout, with Python 3.10 or later:

```bash
python -I -S -B scripts/run-fabric.py project install /path/to/project --source . --client codex --preview --json
python -I -S -B scripts/run-fabric.py project install /path/to/project --source . --client codex --apply --expected-preview-sha256 <preview_sha256> --json
python -I -S -B /path/to/project/.agent-fabric/runtime/bin/ai-agent-fabric.py project status /path/to/project --json
```

Use an existing target. Fabric creates project contracts for a fresh target and
preserves compatible existing contracts byte for byte. Review the installation
inventory and any Git-local exclusions in the preview before applying its digest.
`client_activation: none` means the runtime is ready for its pinned launcher. Codex
Desktop delivery requires the separate adapter stage below. Existing installations
can preview a [Git cleanup](docs/project-onboarding.md#git-cleanup-for-an-existing-project-only-installation)
without changing their release or binding. See [project-only onboarding](docs/project-onboarding.md#project-only-runtime).

### Optional project-local Codex adapter

After the separate runtime installation, use its pinned launcher:

```bash
python -I -S -B /path/to/project/.agent-fabric/runtime/bin/ai-agent-fabric.py project codex-install /path/to/project --preview --json
python -I -S -B /path/to/project/.agent-fabric/runtime/bin/ai-agent-fabric.py project codex-install /path/to/project --apply --expected-preview-sha256 <adapter_preview_sha256> --json
python -I -S -B /path/to/project/.agent-fabric/runtime/bin/ai-agent-fabric.py project codex-status /path/to/project --json
```

This installs nine persona TOML files under `.codex/agents` and two relative
skill links under `.agents/skills` for project entry and New Product. Any existing
`.codex` entry blocks a first-time project adapter install, including an empty
directory. Do not remove or replace existing user state to proceed. Review Git-local
exclusions in the adapter preview. See [adapter installation and recovery](docs/global-distribution.md#optional-project-adapter-stage).

`file_installation: installed` means only that the adapter files and links are observable
on the filesystem. **Desktop discovery and claim/restore are unverified.** Root transfers a
task manually to a real separate Socrates chat; only that chat may claim with its real
Desktop thread ID. If identity or reopening is unavailable, stop—do not invent an ID,
call a fictitious Desktop API or substitute native subagents.
See [the next-machine procedure](docs/using-fabric.md#project-local-codex-next-machine-validation).

### User-level distribution and client adapters

For a first installation from a source checkout with Python 3.10 or later, inspect and
install the versioned release, then preview and enable the selected user-level
client adapter. Install the Fabric plugin separately if you want its Codex Desktop
skills and hook.

```bash
python scripts/run-fabric.py distribution install-release . --preview
python scripts/run-fabric.py distribution install-release .
ai-agent-fabric distribution enable-client codex --preview
ai-agent-fabric distribution enable-client codex
```

Review each preview before the corresponding write. Replace `codex` with `copilot`
or `claude` for the supported client surface. After installation, use the global
launcher to inspect and explicitly bind a target project:

```bash
ai-agent-fabric project status /path/to/project --json
ai-agent-fabric project init /path/to/project --client codex --preview
ai-agent-fabric project init /path/to/project --client codex
```

The global launcher must be available on your shell's path. On Windows without a
configured Bash launcher, use the installed Python launcher named in the Fabric
bootstrap. See [user-level project binding](#bind-a-project-to-a-user-level-release) for
the client and ownership boundaries. For an existing installation, check the
[cross-version installer limitation](docs/global-distribution.md#release-layout)
before upgrading.

Use [New Product discovery](docs/new-product.md) in Codex Desktop to develop an idea
into an owner-approved MVP before implementation planning.

## At a glance

```text
user request
  -> Root reads project context and prepares or restores a task packet
  -> separate Socrates chat claims the task or resumes its saved binding
  -> Socrates records and dispatches a bounded request
  -> specialist submits a typed result to the project-local outbox
  -> Socrates acknowledges the result and advances the next gate
```

The release supplies the common protocol. A bound project supplies only its own facts:
requirements, profile, enabled capabilities, integrations, and task artifacts.

## Roles

The selected release owns the canonical, machine-readable role profiles; their readable
companions are in [`docs/agents`](docs/agents/README.md).

| Role | Persona | Responsibility |
| --- | --- | --- |
| Orchestrator | Socrates | Owns task state, delegates bounded work, records durable evidence, and decides the next gate. |
| Explore | Aristotle | Establishes evidence, usage maps, dependencies, and conflicts. |
| Plan | Plato | Produces a scoped implementation and validation plan from current evidence. |
| Opponent | Kepler | Challenges evidence and plans without silently expanding scope. |
| Dev | Heracles | Implements approved, bounded changes. |
| Review | Athena | Reviews changed work against acceptance criteria and evidence. |
| Design | Daedalus | Designs and verifies project user interfaces within approved scope. |
| Validation | Euclid | Validates enabled project contracts and assertions. |
| Maintenance | Metis | Optionally inspects project-local maintenance; Socrates invokes the bounded apply action. |

The optional Metis profile and maintenance commands shown here describe this source
tree; a bound project has only the capabilities in its pinned installed release.

Socrates owns durable task evidence. Specialists receive a dispatched contract and
submit typed findings and artifact references to the local outbox. Socrates
acknowledges the result into durable memory. See [delegation](docs/delegation.md)
for the request, result and evidence contracts.

## Architecture and boundaries

```text
user-level launcher + versioned release  -- explicit binding --+
                                                               |
project-only pinned launcher + release   -- installed binding -+
                                                               v
                                                    target project profile
                                                    local tasks, memory, Harness
```

The core contains no customer-specific identifiers, credentials, machine paths,
services, tracker rules, or target-repository facts. Those belong only to the target's local profile and
selected adapter. See [architecture](docs/architecture.md) and
[project profiles](docs/project-profile.md).

### Global-to-project configuration flow

This diagram shows the user-level distribution. Each project explicitly pins a
release in that distribution.

```mermaid
flowchart TD
    fabricHome["Global Fabric home"]
    release["Versioned release\nroles, gates, canonical skills"]
    launcher["Global launcher\nai-agent-fabric"]
    codexDesktop["Codex Desktop\nplugin skills + managed AGENTS block"]
    codexCli["Codex CLI\nmanaged AGENTS block + launcher"]
    copilot["Copilot CLI\nmanaged user bootstrap"]
    claude["Claude Code\nmanaged user import"]
    binding["Project binding\n.agent-fabric/fabric-binding.json"]
    profile["Project profile and overlay\n.agent-fabric/profile.json\n.agent-fabric/project-overlay.md"]
    taskPackage["Task package\ndocs/specs/active/task-id"]
    memory["Project memory\n.agent-fabric/memory.db"]
    harness["Project Harness\ntrace, signals, retrospective cursor"]
    socrates["Socrates protocol\nonly durable-memory writer"]

    fabricHome --> release
    fabricHome --> launcher
    release --> codexDesktop
    release --> codexCli
    release --> copilot
    release --> claude
    codexDesktop --> binding
    codexCli --> binding
    copilot --> binding
    claude --> binding
    binding --> profile
    binding --> socrates
    profile --> socrates
    taskPackage --> socrates
    memory --> socrates
    socrates --> taskPackage
    socrates --> memory
    socrates --> harness
```

The diagram shows ownership as well as loading: global release files are reusable, but
the binding selects one release for one project. Task packages, memory, and Harness data
remain project-local; a client plugin or bootstrap never makes them global.

### Target per-project orchestration flow

```mermaid
flowchart TD
    user["User"] --> root["Root\nentry and recovery coordinator"]
    root -->|plugin handoff or manual project-only transfer| socrates["Separate Socrates chat\nclaims task with its actual thread ID"]
    state["Project state\nbinding, profile, task, memory"] --> socrates
    socrates -->|delegates discovery| aristotle["Aristotle\nresearch and dependency evidence"]
    aristotle -->|typed findings| socrates
    socrates -->|delegates planning| plato["Plato\nscoped plan"]
    plato -->|plan| socrates
    socrates -->|requests challenge| kepler["Kepler\nevidence and scope challenge"]
    kepler -->|verdict| socrates
    socrates -->|asks approval| human["Human\nscope and decision gate"]
    human -->|approval or direction| socrates
    socrates -->|delegates approved work| heracles["Heracles\nimplementation"]
    heracles -->|result and artifacts| socrates
    socrates -->|delegates review| athena["Athena\nchange review"]
    athena -->|review result| socrates
    socrates -->|delegates validation| euclid["Euclid\nenabled contract validation"]
    euclid -->|validation evidence| socrates
    socrates -->|records trace, signal, evidence| harness["Project Harness\ntrace, signals, retrospective cursor"]
    harness -->|retrospective input| socrates
    socrates -->|archives evidence| archive["Task package and archive"]
```

`start --apply` creates a task package and a pending Socrates chat request.
`restore` returns the saved chat binding or the pending request. Root handles entry
and recovery. Project-only Codex requires manual transfer or reopening. The plugin
uses its separate-chat handoff on a supported surface. Socrates alone claims the
task and persists acknowledged specialist evidence.

## Bind a project to a user-level release

For a first installation from a development checkout, preview every write first:

```bash
python scripts/run-fabric.py distribution install-release . --preview
python scripts/run-fabric.py distribution install-release .

ai-agent-fabric distribution enable-client codex --preview
ai-agent-fabric distribution enable-client codex
```

After installation, use the global launcher. Merely opening a repository never creates
Fabric state:

```bash
# Read-only discovery
ai-agent-fabric project status /path/to/project --json

# Explicit preview before binding a project
ai-agent-fabric project init /path/to/project --client codex --preview
```

Fabric detects the host, Bash, Python, Git, and selected client before choosing a
declared project command. On Windows, a detected Git Bash is preferred over a WSL shim.
See [global distribution](docs/global-distribution.md) and
[project onboarding](docs/project-onboarding.md).

## Client delivery: bootstraps and skills

Fabric keeps one canonical copy of its reusable workflow skills in the installed
Fabric home:

```text
<fabric-home>/
  skills/
    work/SKILL.md       # route one project to restore or new-task intake
    start/SKILL.md      # preview and create a task package
    restore/SKILL.md    # read task context without restarting work
    harness/SKILL.md    # review project-local behavioural signals
    guards/SKILL.md     # process concrete evidenced failures through Socrates
  adapters/<client>/bootstrap.md
```

The client never receives a copy of a project's memory, task package, credentials, or
profile in its skill installation. Those remain below the bound repository's
`.agent-fabric/` directory and `docs/specs/`.

| Client surface | User-level bootstrap | How Fabric skills are delivered | Project layer |
| --- | --- | --- | --- |
| Codex Desktop | Managed Fabric block in `~/.codex/AGENTS.md`. | The Codex plugin package ships the Fabric skills and exposes them under the plugin namespace, for example `$agent-fabric:agent-fabric-work`. The plugin installation is the normal delivery path; it does not require direct links in `~/.codex/skills`. | The bootstrap reads `.agent-fabric/fabric-binding.json` and `.agent-fabric/project-overlay.md`. Repository `AGENTS.md` remains project-owned. |
| Codex CLI | The same managed Fabric block in `~/.codex/AGENTS.md`, plus the global launcher. | It uses the bootstrap-and-launcher protocol. It is not limited to the Desktop plugin cache; direct links in `~/.codex/skills` are not required by the plugin installation. | The same binding and project overlay; repository `AGENTS.md` remains project-owned. |
| GitHub Copilot CLI | Managed Fabric block in `~/.copilot/copilot-instructions.md`. | The bootstrap points at the canonical Fabric release and launcher. This release verifies Copilot **CLI** only; it does not claim an IDE-extension adapter. | The same binding and project overlay; existing `.github/copilot-instructions.md`, `.github/instructions/`, and `.github/agents/` remain project-owned. |
| Claude Code | `~/.claude/CLAUDE.md` imports the Fabric bootstrap from the installed release. | The bootstrap points at the canonical Fabric release and launcher. This release verifies **Claude Code** only; it does not claim an adapter for Claude's web or cloud chat surfaces. | The same binding and project overlay; existing `CLAUDE.md` and `.claude/` files remain project-owned. |

### Examples

**Codex Desktop** loads the plugin-provided task router directly in a conversation:

```text
$agent-fabric:agent-fabric-work
```

The skill reads the bound project's context and invokes the global launcher. It does
not carry task state inside the plugin cache.

**Codex CLI**, **Copilot CLI**, and **Claude Code** load their applicable user-level
bootstrap, then discover the bound project. Their common portable control plane is:

```bash
ai-agent-fabric work /path/to/project --json
ai-agent-fabric restore /path/to/project <task-id> --json
```

Loading differs by client: Codex uses ordered global-then-repository instructions,
Copilot combines applicable instruction files, and Claude treats applicable `CLAUDE.md`
layers as additive. Fabric's managed block is installed, backed up, rolled back, and
uninstalled only through the selected adapter lifecycle; it never replaces a user-owned
instruction file. The Codex plugin includes a trusted, read-only `SessionStart` hook:
after the user reviews and trusts its hash, it supplies the numbered local task list to
the session. It never reads conversation text, starts work, or writes a signal. Copilot
and cloud behavior are explicitly bounded in [client-adapter evidence](docs/client-adapter-evidence.md).

Read [Using Fabric in a project](docs/using-fabric.md) before the first task. It shows
the task-picker, restore packet, Guard decisions, Harness signals, and the boundary
between a source branch, an installed release, and a project's binding.

## Commands and entry points

Project-local task and memory writes require a bound project. Distribution installation
and project initialization are separate, explicitly previewed operations. The installed
launcher exposes these command groups:

| Need | Command | What it does |
| --- | --- | --- |
| Inspect a project | `project status <project> --json` | Read-only binding and release status. |
| Observe tasks | `observe <project> <task-id>... --json` | Read durable task snapshots; reconcile them with client chat state. |
| Enter work | `work <project> [task-id] --json` | Read-only router: returns a restore, new-task intake or task-selection route. |
| Start a task | `start <project> --title "..." --type planned --json` | Preview by default; `--apply` creates the package and a pending separate-Socrates-chat claim. |
| Choose or restore task context | `restore <project> [number\|title\|task-id] --json` | Without a selection, shows numbered active tasks. A number, exact title, or id restores the selected task. |
| Claim a Socrates chat | `socrates claim <project> --session <task-id> --thread-id <chat-thread-id> --json` | Binds the one separate Socrates chat and activates its lifecycle. |
| Process a concrete failure | `guards failure <project> ... --json` | Records Socrates-owned failure and Guard outcome from an existing evidence artifact; returns retry, block, or escalation. |
| Advance task checklist | `socrates step <project> ... --json` | Socrates-only ordered step transition; completed steps cannot be restarted by restore. |
| Diagnose a task | `socrates diagnose <project> --session <task-id> --json` | Read-only lifecycle and Guard state with a reason and recommended next action. |
| Inspect the host | `detect --json` | Read-only capability report. |
| Inspect Harness | `harness health <project> --json` | Read-only health report for local state and pinned release. |
| Preview maintenance | `harness maintenance-preview <project> --task-id <task-id> --candidate <file> --json` | Check a project-local candidate against enabled policy; no files or commands are changed. |
| Apply maintenance | `harness maintenance-apply <project> --task-id <task-id> --candidate <file> --json` | Apply one approved text edit after practical conflict checks; no external command or delivery is run. |

Use the launcher's `--help` for exact arguments. User-level bindings use the
installed launcher. Project-only bindings use
`python -I -S -B .agent-fabric/runtime/bin/ai-agent-fabric.py` from the target root. The [CLI operations guide](docs/cli.md)
describes prerequisites, state changes, examples and next steps.

## Tasks, memory, and recovery

Fabric deliberately keeps three recovery surfaces separate:

```text
work router                 task package                 local memory
-----------                 ------------                 ------------
choose one task       ->    spec / plan / evidence   ->  session + records
or new-task intake          checklist / session state      requests + result outbox
        |                           |                            |
        +---------------------------+----------------------------+
                                    |
                                    v
                         Socrates decides the next safe action
```

### Task packages

Planned work has a package under `docs/specs/active/<task-id>/` containing a spec,
research, plan, Kepler verdict, task list, evidence, and session state. Small bugs use
a lighter package. A completed step identifies evidence; a skipped step identifies its
reason. A task package is the durable, reviewable source of scope.

Historical self-hosted task packages in new clones are partial because their research
documents are excluded from the current repository tree. Local copies exist only in
the original working copy where they were preserved. Restoring those older packages
or verifying their recorded hashes is therefore not guaranteed in a clean clone.

### Project-local memory

Each bound project stores its episodic state in `.agent-fabric/memory.db`. It contains
orchestrator sessions, non-secret evidence records, bounded delegation requests, and
the specialist-result outbox. It is never shared with another project or the global
Fabric release.

Socrates starts or reactivates a task session, records decisions and evidence, queues a
delegation request, and acknowledges completed specialist results. Specialists use
`memory submit-result` to enqueue a result for their own dispatched request. The
supported read/recovery commands are:

```bash
ai-agent-fabric memory restore /path/to/project --session <task-id> --json
ai-agent-fabric memory pending-requests /path/to/project --session <task-id> --json
ai-agent-fabric memory pending-results /path/to/project --session <task-id> --json
```

Memory stores identifiers and typed, non-secret evidence. Detailed findings remain in
the task artifacts; credentials are never recorded in memory, task packages, commands,
or Harness logs.

### What “restore” means

| Command | Restores or reads | Does not do |
| --- | --- | --- |
| `work <project>` | Routes to one active task or new-task intake. | Start implementation or mutate state. |
| `restore <project> <task-id>` | Task artifacts, local session context, and pending delegation results. | Run a project command, edit files, or advance a task. |
| `memory restore <project> --session <task-id>` | The memory record for one orchestrator session. | Change the session. |
| `harness resume <project> <task-id>` | A read-only snapshot of Fabric task and Harness context. | Start services, contact trackers, or change state. |

This distinction is intentional: a recovery command can reconstruct context after a
crash without silently resuming execution. Socrates reads the restored state, identifies
the first unfinished safe step, and waits for the applicable workflow direction.

A claimed Socrates step transition does not leave the next internal action as a passive
label: it marks that successor `in-progress` atomically. The returned continuation is
either `resume`, `await-owner-approval`, `blocked`, `escalated`, or `completed`.
Every non-running continuation includes a machine-readable reason and recommended next
action, so the owner receives an actionable stop explanation rather than silence.

When the owner has declared autonomous delivery for a task, the durable workflow also
requires its `rollout` step after review and validation. It authorizes one bounded
delivery sequence: task-scoped commit, push to the configured remote, and the project's
declared release action, without asking again for each command. Completion is blocked
until delivery evidence is recorded; only a Guard outcome, unavailable declared
mechanism, or a new scope or credential requirement returns an actionable stop request.

`restore` refuses to invent a new empty memory database for an existing task package.
That missing-state condition is surfaced for recovery instead of restarting completed work.

### Choosing a task when you do not remember its identifier

Use `restore <project> --json` when you do not remember the task. It performs no
restore yet and returns a numbered list of every active task. Supply the displayed
number, exact title, or task id to restore it. `work <project> --json` remains the
read-only router used by the skill before work begins; it also reports whether the
next path is start, restore, or task selection.

## Delegation and the lifecycle

```text
Socrates submits and dispatches a request
  -> specialist reads declared task artifacts
  -> specialist submits a typed result to the project-local outbox
  -> Socrates acknowledges the result into durable evidence
  -> immutable gate checks the required evidence labels
  -> Socrates chooses the next bounded action
```

Delegation payloads reference project-relative artifacts rather than duplicating a
mutable prompt. They reject secret-like keys and common credential formats. Pending
results have idempotency keys, so an interruption cannot silently duplicate a durable
record. See the [delegation contract](docs/delegation.md), [memory boundary](docs/memory.md),
and [gates](docs/gates.md).

## Workflow and approvals

```text
new request
  -> work router
  -> local correction | small bug | planned work
                                  -> spec -> research -> plan
                                                 -> Kepler verdict
                                                 -> owner decisions required by the selected workflow
                                                 -> scoped implementation
                                                 -> Athena review -> validation
                                                 -> evidence -> close-out
                                                 -> authorized rollout when required -> archive
```

For planned work, Aristotle establishes evidence, Plato creates the bounded plan, and
Kepler independently challenges it. Heracles implements only approved scope. Athena
reviews changed work; Euclid validates only when the project enables that capability.
New Product MVP approval and reviewed-plan approval are separate decisions. Other
owner decisions depend on the selected workflow and any Guard outcome.
Read the [portable workflow](docs/workflow.md) and [task specifications](docs/task-specs.md).
The [project journal](docs/cli.md#project-journal-and-release-notes) records completed
tasks from evidenced close-out facts. Select confirmed tasks explicitly to generate
local versioned release notes.

## Harness: learning from agent friction

Harness is a project-local retrospective loop. Review does not modify instructions;
the separate optional maintenance action applies only a specifically approved, narrow
project-local configuration candidate. Harness stores identifier-only audit data under
`.agent-fabric/harness/`:

```text
trace.jsonl                 gate/checkpoint audit events
signals.jsonl               behavioural signals, never chat transcripts
retrospective-state.json    immutable watermark of the last approved review
```

```text
Socrates records a bounded signal
  -> retrospective input since the last approved watermark
  -> evidence-backed report
  -> Kepler review
  -> human accepts, rejects, or defers proposals
  -> close retrospective advances the local cursor
```

Relevant categories include `user-correction`, `missed-instruction`,
`scope-violation`, `memory-gap`, `repeated-failure`, and `friction`. A signal is a lead,
not proof; the task artifact provides the evidence.

```bash
ai-agent-fabric socrates signal /path/to/project \
  --category user-correction --task-id <task-id> \
  --artifact docs/specs/active/<task-id>/evidence/feedback.md

ai-agent-fabric harness review /path/to/project --json
```

Client lifecycle hooks are adapter-owned. When an adapter has no installed hook,
Fabric does not claim to read private chat history or capture corrections automatically:
the configured Socrates workflow invokes the explicit command. See [Harness](docs/harness.md).

### Errors, signals, and Guards

There are two different records; they must not be conflated.

```mermaid
flowchart LR
    failure["Concrete command or gate failure"] --> evidence["Task evidence artifact\nwhat failed and how it was observed"]
    correction["User corrects agent behaviour"] --> signal["Socrates records minimal Harness signal\ncategory + task id + artifact reference"]
    evidence --> failureRecord["Structured failure record\nfor Guards"]
    signal --> retrospective["Harness retrospective\npattern investigation only"]
    failureRecord --> guards["Guards / Process Gate\nblock, retry, or escalate by policy"]
    guards --> socrates["Socrates selects the next safe action"]
    retrospective --> kepler["Kepler + human review\nbounded improvement proposal"]
```

`guards failure` records the left-hand path: Socrates supplies a stable failure key,
a stable incident key, a release-declared Guard, and an existing project-local evidence artifact. The pinned
Guard registry supplies taxonomy and policy. The durable outcome is `block`, `retry`,
or `escalate`; it is included in the next task restore.
The command does not rerun work itself. `socrates signal` remains the independent
right-hand path: a correction is retrospective input, never automatic Guard execution.
See [Guards](docs/guards.md).

## Current status

The latest source entry in the release history is 0.1.43; a bound project may use a
different pinned release. Run `project context <project> --json` to inspect its version.

The core adaptation and Windows/Git-Bash validation are recorded in this repository.
WSL, native Linux, and unavailable client-delivery variants remain explicit unverified
or unsupported rows rather than implied support. See the
[validation matrix](docs/validation-matrix.md).

The current release defines Socrates as the orchestration role and durable-memory
writer. `start --apply` prepares a task for a separate Socrates chat; the chat's
explicit `socrates claim` activates its lifecycle. `restore` returns the binding needed to
reopen the same chat. There is no standalone `start orchestrator` command.

## Development

The isolated test suite is run as a validation activity:

```bash
python scripts/run-tests.py
```

Before changing the runtime, read [AGENTS.md](AGENTS.md), then
[architecture](docs/architecture.md) and [project profile](docs/project-profile.md).

## Documentation map

- [Architecture](docs/architecture.md)
- [Agent profiles](docs/agents/README.md)
- [Workflow](docs/workflow.md)
- [Memory boundary](docs/memory.md)
- [Delegation](docs/delegation.md)
- [Harness](docs/harness.md)
- [Guards](docs/guards.md)
- [Gates](docs/gates.md)
- [Client adapters](docs/agent-clients.md)
- [Project onboarding and existing-installation Git cleanup](docs/project-onboarding.md)
- [Global distribution and updates](docs/global-distribution.md)
- [CLI operations and release notes](docs/cli.md#project-journal-and-release-notes)
- [Release history](CHANGELOG.md)
- [Security and secret entry](docs/security/secret-entry.md)
