# CLI operations

### Local Command Center

Run `ai-agent-fabric project command-center <project>` with the selected Fabric
installation, or `python -I -S -B .agent-fabric/runtime/bin/ai-agent-fabric.py project command-center .`
from a project-only binding whose pinned release includes the Command Center.
The foreground process opens the browser and stops with Ctrl+C. It serves a
read-only project-data snapshot for one bound project on an ephemeral IPv4
loopback port. It has no project switching, arbitrary file access or writes.
Unsupported data remains labelled; capture time does not establish freshness or
live activity. Preferences are kept by the browser for that origin, which may
change on restart. The session capability and browser are not a defense against
local users, processes, or browser extensions able to inspect that session.

Release authors build the bundled assets from `command-center/` with Node 24,
`npm ci`, and `npm run build`, and include `command-center/dist` in the reviewed
release source. Normal and project-only release manifests hash these files.
Neither Node nor a CDN is required at runtime. Missing assets cause the command
to fail; use the established release upgrade and rollback procedures rather than
modifying an installed release in place.

### Project data snapshot

`project data <project> --json` returns the version-1 project data snapshot from
the selected, validated project binding and pinned release. A release lacking
`schemas/project-data-v1.schema.json` is reported as unsupported; this command
does not update a release, create memory, or fall back to another installation.
The schema specifies the field whitelist and source-specific status and reason
codes. A snapshot is recorded state, not proof of current agent activity; capture
times are not source freshness or cross-source atomicity guarantees.

The snapshot exposes validated project metadata, active task metadata, the
selected release's role catalog and a Harness signal-window summary. On supported
Windows NTFS projects it can also read a prior explicit lifecycle and Guard export;
it never opens SQLite or produces that export. Health remains unsupported.
Unknown data is never substituted with an empty list. Raw prompts, chat identities,
arbitrary paths, signal content and unrestricted artifacts are excluded.

The `project` group comes from the validated profile and binding; `tasks` from
active task metadata; `roles` from the pinned release's agent profiles; and
`harness` from the project-local retrospective signal window. Each group carries
its own observation time and error status. The schema also reserves the approved
shapes for `lifecycle`, `guards`, and `health`. A missing task export or Harness
signal log is unavailable;
an existing empty log represents an empty recorded window.

### Explicit task export

Run `project export-tasks <project> --json` using the project's selected pinned
runtime. This explicit operation writes `.agent-fabric/task-export/` and requires
that directory to be Git-ignored and untracked. It fails closed when that condition,
the private ACL, local NTFS, binding identity or supported source schema cannot be
verified. The store serializes cooperating exporters and publishes a bounded,
atomic replacement. Its random binding ID is a local consistency check; copying a
project copies the ID and does not authenticate the clone.

The operation reads SQLite in one deferred transaction. Its 1-second busy timeout
and 2-second progress cancellation target are best effort and do not bound stalled
I/O. A rollback-mode read can delay a writer's commit; WAL reading can interact with
shared-memory and sidecar files and can delay checkpointing. Task packages and the
database are observed separately, not as one atomic state. Export timestamps are
collection observations, not times when a task or Guard last changed. Command Center
refresh rereads an existing export; it does not run this command. Less than 24 hours
is within the display policy; 24 hours or older is stale, while a future timestamp or
invalid clock has unknown freshness. None of these states proves live activity.
The version-1 API reports an accessible stale export as `available`, with its
`observed_at` set to collection completion; consumers must calculate freshness from
that time, not interpret `available` as fresh. The Git exclusion is checked for
the exact temporary filename before it is created, but external changes to Git
configuration after the check are not synchronized with the exporter.

Use the installed `ai-agent-fabric` launcher for a user-level binding. Replace
`ai-agent-fabric` in task examples with
`python -I -S -B <project>/.agent-fabric/runtime/bin/ai-agent-fabric.py` for a
project-only binding. Use the selected trusted source wrapper for the explicit
source installation, project-only update or Git cleanup shown below.
Use `--help` after any command for its exact arguments. A path named `<project>` is
the selected repository; `--home` selects a Fabric installation where supported.
`--json` selects structured output and does not itself make an operation read-only.

## Explicit project-only installation

From the reviewed source checkout:

```bash
python -I -S -B scripts/run-fabric.py project install <target> --source <source> --client codex --preview --json
python -I -S -B scripts/run-fabric.py project install <target> --source <source> --client codex --apply --expected-preview-sha256 <preview_sha256> --json
```

Invoke the selected source's own script; cross-source dispatch is refused. The target
must already exist. A fresh target gets the default contracts. A contract-only
target must supply all six compatible files and vacant generated paths. Exactly one
of `--preview` or `--apply` is required. Preview returns `preview_sha256`, the source
digest, project-relative `files`, `directories`, possible SQLite
`transient_paths`, and the Git exclusion plan. Apply rechecks the reviewed digest
and writes project-owned state under `.agent-fabric`. It publishes any planned
exclusions in local Git metadata after the final receipt and ownership checks. See [project-only Git policy](global-distribution.md#project-only-git-policy).

Use `--client copilot` for a Copilot-only project runtime. To bind both clients on
a fresh install, use `--client codex --also-client copilot` (or the reverse)
on both preview and apply. The first client remains the installation's primary
client. A dual binding uses schema version 2 with the primary client first in
`clients`. Both clients use the same pinned release, task packages, SQLite database,
and project overlay. Installation prepares TOML and Markdown definitions inside the
release. Use the pinned launcher to preview and enable the Copilot adapter on a
Copilot-only, dual, or previously Codex-only project:

```bash
ai-agent-fabric project copilot-install <target> --preview --json
ai-agent-fabric project copilot-install <target> --apply --expected-preview-sha256 <preview_sha256> --json
```

The adapter copies the pinned Markdown definitions to `.github/agents`, adds
Copilot to an existing Codex binding without touching SQLite, and refuses to
overwrite a project-owned agent of the same name. File installation is not
proof that a running Copilot session discovered the files. A runtime update
replaces managed Codex and Copilot definitions with the target release versions.
If a managed definition was edited locally, the update stops and lists the
affected paths and their pinned originals. Back up any local changes you want to
keep outside the managed agents directory, restore the pinned originals, then
review a fresh update preview.

After installation, explicitly use:

```bash
python -I -S -B <target>/.agent-fabric/runtime/bin/ai-agent-fabric.py project status <target> --json
python -I -S -B <target>/.agent-fabric/runtime/bin/ai-agent-fabric.py project context <target> --json
```

The launcher pins this target, local home and release; it cannot dispatch
`distribution`, `bootstrap` or `project init/install`, or accept another target/home.
Existing local workflow CLI operations remain available. Dormant project persona
profiles are prepared in the release; no Desktop plugin or automatic Socrates handoff
is supplied.
`client_activation` is `none`. There is no project-only uninstall command.

`project context <target> --client <client>` and `project agent-context <target>
--client <client> --role <role>` select a bound client. For `start` and `restore`,
Root passes the verified host as `--request-client` and adds `--client` only
for an explicit owner override to a bound client. `restore` returns the same
durable task state regardless of this selection; it does not claim or transfer
the task. Its `socrates_chat_request` distinguishes the selected client from
the saved owner and indicates exact reopen, new chat, explicit handoff or a blocker.

After `start --apply`, Root routes the task before handing it to Socrates. Request
the exact project Root host operation, execute it through the selected client's
supported host tools, and validate each response:

```bash
ai-agent-fabric root-chat request <target> <task-id> --title "<task-title>" --client codex --json
ai-agent-fabric root-chat result <target> --request '<host-request-json>' --result '<host-result-json>' --json
```

Repeat `root-chat result` with each returned next request. The host must inventory
both active and archived project-thread history through every page, classify all
threads, verify the exact client/project/thread identity, and read back the task
acknowledgement. Root creation is blocked when inventory is incomplete or any
existing thread is unclassified. The launcher cannot call Desktop chat APIs itself.
In this session the verified operation path is Codex. Clients without a documented
equivalent host adapter return `unsupported`. Do not report delivery until the final
result confirms the exact task receipt.

For a missing task manifest, first inspect the evidence-bound recovery preview:

```bash
ai-agent-fabric spec recover-metadata <target> <task-id> --json
ai-agent-fabric spec recover-metadata <target> <task-id> --apply --reviewed-preview-sha256 <preview_sha256> --json
```

Application requires a complete, conflict-free preview and creates only the missing
`task.json`. It does not change task memory or approvals. If evidence changes, inspect
a fresh preview. Unknown values may be supplied through `--owner-values '<json>'` and
are attributed in the preview. If supplied on preview, repeat the identical
`--owner-values` JSON on apply so the reviewed preview digest matches.

On a dual binding, initial `socrates claim` requires `--client codex` or
`--client copilot` and the real ID of that client's visible Socrates session.
Transfers work within a single-client binding when the destination client is bound,
and retain the existing dual-client path. To move an unfinished task, stop the old
session's work, reconcile in-flight actions, and open a fresh destination session.
Preview the exact handoff:

```bash
ai-agent-fabric socrates transfer <target> --session <task-id> --from-thread-id <old-id> --to-client copilot --to-thread-id <new-id> --json
```

Keep the source session quiescent through transfer and verify the fresh
destination ID from the visible destination session. If either prerequisite is
unavailable, stop. Present one exact preview and obtain an explicit decision
about that transfer; “Approve this transfer” is sufficient. Repeat the same
command with:

```text
--apply --decision approve --decision-reference <actual-chat-and-message-reference> --reviewed-preview-sha256 <preview_sha256> --previewed-at <previewed_at> --source-quiescent --destination-verified
```

For a legacy claim with no saved source client in a single-client project, add
`--source-client-verification '{"client":"codex","reference":"<actual-source-thread-evidence>"}'`
to both preview and apply. The client must match the sole bound destination, and the
verification is covered by the preview hash. A legacy claim in a multi-client binding
remains blocked until its source client is established.

Use a unique short reference to the actual decision, not the transcript. Do not
apply a denial or infer consent. The decision is bound to this project, task, old
and new identities and exact preview; it expires with the preview after 15 minutes.
Fabric rechecks ownership, task state and destination reuse inside the transfer
transaction. It records the decision without advancing the workflow or replacing
pending work, and rejects reuse of the decision reference. Alternatively,
`--apply` alone presents its own preview for an interactive `yes`. This is
operator-attested: Fabric does not stop a running client, authenticate IDs against
either vendor, or revoke OS-level file access. New Product transfer is not supported.

### Launch a client

From the bound project root, run `ai-agent-fabric launch copilot` or
`ai-agent-fabric launch codex`. The pinned launcher also accepts `launch <client>`
and uses its own project regardless of the current directory. For a project-only
installation, the selected client must have its project adapter installed.
The command opens the local CLI in the project directory; it does not install an
adapter, change the binding, create a task, or claim or transfer an existing task.
`launch cloud` is reserved and reports that no provider is configured.
See `ai-agent-fabric launch --help`.

### Discovering tools from either client

Use the same pinned launcher from Codex or Copilot:

```bash
ai-agent-fabric project tools <target> --json
ai-agent-fabric project command-preview <target> <name> --json
```

The versioned catalog separates Fabric tool contracts from project commands
declared in the existing project profile. The catalog lists names and command
families; use `command-preview` to resolve one declaration on the current host.
Neither command executes project code, grants permissions, or changes task state.
In JSON mode a resolution failure returns exit code `1` and `error.code`.

### Project-only update and recovery

Use an up-to-date installed Fabric dispatcher **outside** the target runtime, or
the independently reviewed external checkout procedure below.
With no `--source`, the default is a read-only target preview from the highest
numeric official stable release with the uploaded ZIP and `fabric-release.json`.
The preview reports the installed and exact proposed versions, release and asset
identities, and excluded releases. It uses a private per-user cache outside the
target and requires a configured `github.com` login. GitHub's editable “Latest”
label and generated source archives are not used. If the selected complete
release cannot be verified or is incompatible, the command stops rather than
falling back to an older release.

```bash
ai-agent-fabric project update <target> --json
ai-agent-fabric project update <target> --apply --expected-preview-sha256 <preview_sha256> --offline-confirmed --json
ai-agent-fabric project recover <target> --preview --json
ai-agent-fabric project recover <target> --repair --expected-preview-sha256 <recovery_preview_sha256> --offline-confirmed --json
ai-agent-fabric project recover <target> --rollback --expected-preview-sha256 <recovery_preview_sha256> --offline-confirmed --json
```

Apply never reselects latest. It uses the exact preview receipt; recovery uses
the receipt bound to the interrupted journal and a new recovery preview digest.
Retain the cache receipts through update and recovery. A missing stage may be
refetched only from the same release and asset IDs with identical verified bytes.
On Windows, the root of this reproducible cache may be lost after an interruption;
no power-loss durability is claimed for its creation in the user profile. If a
preview receipt is missing before apply, run and review a new preview. If a project
update journal or cleanup marker exists, recovery can refetch the exact recorded
release and assets, verify their identity and bytes again, and reconstruct the
original stage; it never selects a newer release as a substitute. The journal and
installation checks remain authoritative, and conflicts stop recovery.
Keep a real maintenance window covering the target, affected Git worktrees, chats,
automation and other consumers throughout apply and any recovery. `--offline-confirmed`
attests that these consumers are stopped and cannot restart during the operation;
a process snapshot alone cannot establish this. If coverage is unknown, do not apply.
The trusted updater
may still contact the official API. These commands neither execute a downloaded
runner nor install Fabric globally or activate clients. If an older target
launcher says to use “trusted source recovery” after an interrupted **official**
update, use the installed command above or the external checkout below, without
`--source`.
Official update requires an anchored, private cache. Native Windows
uses the current user's local profile on fixed NTFS, with owner-only cache ACLs
and handle-relative writes. Effective ACLs that let untrusted principals detach
or replace a cache ancestor are rejected. Redirected, reparse-backed or unsupported storage,
unsafe ownership or ACLs, and unconfirmed metadata durability stop the operation
rather than falling back to pathname writes. This does not change explicit
trusted-source update support. Direct use of the installed Python dispatcher
requires `python -I -S -B <fabric-home>/bin/ai-agent-fabric.py`.

#### Official update without a global installation

Obtain the full reviewed updater merge SHA from the official repository
maintainer's GitHub delivery issue or reviewed PR, independently of the release
asset. Do not take the pin or runner from the downloaded candidate, a mutable
branch or tag, or the target installation. Without that independently published
pin, stop.

In a private location on trusted local storage, separate from the target and its
worktrees, obtain a fresh checkout of the official repository with
`core.autocrlf=false` and detach it at that exact SHA. Use trusted Git, Python and
Bash executables. Before running Python, check that `git rev-parse HEAD` equals
the full pin, HEAD is detached, and
`git --no-pager status --porcelain --untracked-files=all --ignored` is empty.
Compare the raw bytes and file sets of `scripts/run-fabric.py` and `src/` to the
same paths extracted by `git archive <reviewed-sha> scripts/run-fabric.py src`
into a separate private scratch directory (for example with `cmp` and
`diff --no-dereference -r`). Reject links, reparse points, extra files or any
mismatch. Keep the checkout private and unchanged; the runner repeats the pin and
file checks before importing checkout code. This is operator-established source
trust, not self-verification by the runner or the release asset.

From that verified checkout's root, run:

```bash
python -I -S -B scripts/run-fabric.py --reviewed-updater-sha <reviewed-sha> project update <target> --preview --json
python -I -S -B scripts/run-fabric.py --reviewed-updater-sha <reviewed-sha> project update <target> --apply --expected-preview-sha256 <preview_sha256> --offline-confirmed --json
python -I -S -B scripts/run-fabric.py --reviewed-updater-sha <reviewed-sha> project recover <target> --preview --json
python -I -S -B scripts/run-fabric.py --reviewed-updater-sha <reviewed-sha> project recover <target> --repair --expected-preview-sha256 <recovery_preview_sha256> --offline-confirmed --json
```

For an approved rollback use `--rollback` in place of `--repair`. The external
runner uses the same official verification, producer-manifest parity check,
private cache and exact-receipt transaction as the installed dispatcher. It
accepts only receipt-backed official journals on this route. A local-source
journal still requires the original trusted `--source`. Do not start the target
launcher or resume any consumers during pending recovery.

Explicit local, development and offline-source updates still use the runner
belonging to the selected trusted target-release checkout:

```bash
python -I -S -B scripts/run-fabric.py project update <target> --source . --preview --json
python -I -S -B scripts/run-fabric.py project update <target> --source . --apply --expected-preview-sha256 <preview_sha256> --offline-confirmed --json
python -I -S -B scripts/run-fabric.py project update-many <target> <target> --source . --preview --json
python -I -S -B scripts/run-fabric.py project update-many <target> <target> --source . --apply --offline-confirmed --json
python -I -S -B scripts/run-fabric.py project recover <target> --source . --preview --json
python -I -S -B scripts/run-fabric.py project recover <target> --source . --repair --expected-preview-sha256 <preview_sha256> --offline-confirmed --json
python -I -S -B scripts/run-fabric.py project recover <target> --source . --rollback --expected-preview-sha256 <preview_sha256> --offline-confirmed --json
```

`update-many` reviews the aggregate preview interactively and applies projects in order;
it stops on a blocked preview, changed unreviewed state or failure and reports remaining
targets. It does not stop clients or prevent them restarting. `--offline-confirmed` is
the operator's assertion that a maintenance window covering every affected worktree is
already in force and remains in force through update and any recovery. The command does
not accept a digest as a substitute for an explicit preview decision, and noninteractive
agent approval is not supported. Shared Git exclusions may still block a preview.

A client with a supported persistent terminal can keep the same `--apply` invocation
open while an authorized agent presents its exact displayed preview to the authorized
reviewer. Only after an explicit decision on that preview may the agent enter `yes`
into that terminal. This is an agent assertion based on the observed decision, not
authenticated proof of the reviewer's identity or a human terminal confirmation. The
task's plan approval is not approval of an update preview. A changed preview requires
a new decision. Terminal access does not stop consumers or establish an offline window.
For supported client-host observations and narrowly scoped automation pauses, see
[the project-update host protocol](project-update-host-protocol.md).

Review the exact preview and maintain a fully offline project throughout update or
recovery. The recovery preview requires the same trusted source; rollback is only
available while memory still matches the recorded pre-update state. See the
[project-only update and recovery limitations](global-distribution.md#updating-a-project-only-runtime),
including cases that require manual inspection.

### Explicit official Publish

Run `ai-agent-fabric publish` from the official checkout root, using the installed
dispatcher or that checkout's verified pinned project runtime. No version
argument is needed. Publish is separate from delivery: merging to `main` does
not publish. A fresh invocation requires both local `HEAD` and `origin/main`
to match GitHub's current `main`; the command does not fetch or change Git
configuration. It uses the configured GitHub actor and dispatches the
registered workflow at most once per explicit invocation. Success prints the
verified stable version and the exact run and release links. An independently
verified release for the same commit is reported as `pre-existing`, not adopted
as a caller's dispatch receipt.

Publish does not maintain a local invocation ledger. Preserve any known prior
evidence; a known possibly-sent attempt is reconcile-only. A negative
repository read only describes visible GitHub evidence; it does not prove
that an earlier POST cannot still land. Keep the attributable
`possibly-sent` event on stderr and the final JSON result in the caller's
retained record. Use `publish --prior-outcome <json>` to carry known unresolved
output across restarts or a change of `main`. This is read-only and never
accepts a supplied file as a trusted dispatch receipt. `publish --reconcile-only`
never sends and can also inspect repository evidence without a caller receipt.
Do not submit another request to work around a known unresolved attempt.
Without retained launch history, a distinct explicit request can start a
competing run, not another release for the same commit.

The Actions title is literally `Publish`; it is not run identity. Only the
original official run on the selected `main` may create the annotated
`refs/tags/fabric-publish-commit/<full-sha>` claim. A successful create receipt
and exact readback are required before the version ref, draft, uploads or
promotion. The claim is the sole marker for new publications and binds the
exact run, attempt, actor,
invocation, commit, and selected version. Occupied, denied, or ambiguous
creates are never adopted, reclaimed or replayed. Workflow serialization does
not prevent outside writers or guarantee a queued run executes. The claim
protects the cooperating official producer.

The caller verifies the original attempt-1 endpoint, the exact commit claim,
the unique public release and both assets by exact IDs and bytes. Both exact
and repository-only verification also check the declared source, generated
runtime manifest and exact file set. A rerun does not replace attempt 1.
Older formats must independently satisfy their own marker and run bindings;
lightweight markers also require the exact legacy title. Missing or malformed
claim data never falls back to an older format. A lost receipt, failed or canceled run,
observation timeout, or partial release remains unresolved. Keep the reported
IDs; do not rerun or delete a marker, claim, tag or draft to force a retry.
Repository provenance and checksums are not signatures.

### Separate project Codex adapter

Use the **pinned local launcher**, not a source/global launcher:

```bash
python -I -S -B <target>/.agent-fabric/runtime/bin/ai-agent-fabric.py project codex-install <target> --preview --json
python -I -S -B <target>/.agent-fabric/runtime/bin/ai-agent-fabric.py project codex-install <target> --apply --expected-preview-sha256 <adapter_preview_sha256> --json
python -I -S -B <target>/.agent-fabric/runtime/bin/ai-agent-fabric.py project codex-status <target> --json
```

The adapter preview lists newly created directories, three relative native directory `links`,
its local ownership `files`, and the transient pending ownership path. It writes
nothing and does not probe symlink creation or launch Codex. Apply rechecks that
separate digest, Git exclusion plan and the intact pinned runtime before its first write.

Any existing `.codex` blocks install, including empty directories, links and existing
config/instructions/agents. An existing `.agents/skills` may retain unrelated skills,
but both skill link names must be free. No existing file is overwritten; no
config merge, global client write, copy, junction or elevation fallback is available.
If native links cannot be installed/observed, report the exact failing path and
inspect the retained `.agent-fabric/codex-project-pending.json` manually. There is no
automatic retry, repair or uninstall for partially owned state. If the command
reports a completed receipt followed by a Git publication error, use a fresh
`project git-cleanup` preview.

`codex-status` distinguishes filesystem `file_installation` (`absent`, `unmanaged`,
`incomplete`, `invalid`, `installed`) from the independent `desktop_discovery` and
`claim_restore` fields, both always `unverified` in this version. Runtime `status`
and `context` include this separate `project_adapter` report; adapter damage does not
silently convert into a global installation or an active Desktop claim.

### Git cleanup for installed project-only runtime and adapter

From the trusted source checkout implementing this command:

```bash
python -I -S -B scripts/run-fabric.py project git-cleanup <target> --preview --json
python -I -S -B scripts/run-fabric.py project git-cleanup <target> --apply --expected-preview-sha256 <preview_sha256> --json
```

Review the layout and Git exclusions before applying the digest. This updates
local Git exclusions for validated installed assets and preserves the pinned
runtime, memory, tasks, binding, settings and index. Run this after an install whose
receipt completed before Git publication failed. With a legacy pinned launcher,
preview cleanup again if a subsequent adapter installation adds links. See the
[existing-installation procedure](project-onboarding.md#git-cleanup-for-an-existing-project-only-installation).

## Discovery and task routing

| Command | Prerequisites and state change | Typical next step |
| --- | --- | --- |
| `detect` | Reads host capabilities; does not execute a project command. | Inspect requirements with `preflight`. |
| `detect-client <project>` | Reads local client markers; does not bind. | Select the appropriate client explicitly. |
| `preflight <project>` | Reads declared capabilities and host tools. | Resolve missing prerequisites. |
| `work <project> [task-id]` | Requires a bound project; routes without creating a task. | Choose a task or prepare `start`. |
| `start <project> --title <title> --type <class>` | Bound project; preview by default, `--apply` creates task state. | Create or reopen the requested Socrates chat. |
| `restore <project> [selection]` | Bound project; no selection lists tasks, selection restores durable context. It runs no project command. | Reopen the returned Socrates chat. |
| `observe <project> <task-id>...` | Reads independent active or archived durable snapshots, identifies missing or conflicting bindings or packages, and isolates task errors. | Reconcile with supported client observation; this is not a background watcher. |
| `recover-unicode-package <project> <source>` | Existing legacy package; preview by default, `--apply` migrates its local identity and lifecycle. | Claim the returned chat. |

Examples:

```bash
ai-agent-fabric project status /path/to/project --json
ai-agent-fabric work /path/to/project --json
ai-agent-fabric start /path/to/project --title "Fix save error" --type small-bug --json
```

### Explicit New Product discovery

New Product runs in Codex Desktop through either the project-local adapter or the
Codex plugin. Each path needs a real separate Socrates chat. For a project-only
installation, verify the bound Codex project, pinned context and installed adapter
with the local launcher and continue to the task preview below. For the plugin, choose
an existing empty folder, including no hidden entries. Detect the host/Bash and client,
then preview initialization with the user-level launcher:

```text
ai-agent-fabric project init <project> --client codex --require-empty --preview
```

Only after explicit approval of that preview, repeat without `--preview`.
`--require-empty` rechecks the folder before both preview and application; it never
creates a missing folder or removes entries. Initialization writes only the normal
local binding/profile/config/overlay/memory. It does not initialize Git, create a
remote repository, install dependencies, or reinstall global Fabric.

Both paths now preview a separate planned task with their own launcher. This
example uses the user-level launcher:

```text
ai-agent-fabric start <project> --title "<title>" --type planned --new-product --json
```

Repeat with `--apply` only after confirmation. `--new-product` is opt-in and rejected
for `small-bug`. The package and lifecycle remain ordinary planned work, defaulting to
`docs/specs/active/<task-id>/`. Mode is stored in the existing `session-state.md`,
without changing task metadata or the memory schema. Its `Mode: new-product` line and
single `## Next open question` section must be preserved by Socrates.
The existing task-start audit record also preserves the opt-in so removing that
markdown marker cannot turn a newly created New Product task into an ordinary task
to bypass MVP approval.

Start and restore pass `mode`, `skill`, `session_state`, and `next_open_question` to the
separate Socrates chat only for opted-in tasks. Root still only opens/reopens the chat;
brainstorming begins after claim. Ordinary starts/restores retain their existing output
shape. Restore is read-only and neither restarts discovery nor reinitializes the folder.
See the [New Product guide](new-product.md) for both launch paths, handoff and discovery.

New Product adds task-local `mvp-scope.json`, the authoritative MVP contract, distinct
from editable explanatory `spec.md`. Populate the initially empty contract before
preview. Its exact fields are:

```json
{
  "schema_version": 1,
  "scope": ["One offline checklist for one user"],
  "exclusions": ["Synchronization"],
  "acceptance_criteria": ["A saved checklist opens offline"],
  "constraints": []
}
```

All four content fields are arrays of non-blank strings; `scope` and
`acceptance_criteria` must be non-empty. Unknown fields and duplicate JSON keys are
rejected. Object-key order and JSON formatting do not change the canonical SHA-256;
array order and string content remain part of the contract.
Before closing or skipping discovery, claimed Socrates previews the exact MVP binding:

```text
ai-agent-fabric socrates approve-mvp <project> --session <id> --preview --json
```

Preview is read-only and returns structured `scope`, `scope_sha256`, and
`scope_artifact`. `spec_sha256` and `spec_revision` are informational, not approval
inputs. Present the structured contract and relevant explanatory risks to the owner.
After an explicit decision, write concise evidence inside this task's `evidence/`
directory, then record it. If the owner already explicitly decided this exact contract
in chat, cite and record that decision without asking again:

```text
ai-agent-fabric socrates approve-mvp <project> --session <id> --thread-id <current-thread-id> --reviewed-scope-sha256 <scope_sha256> --chat-reference <source> --artifact <task-package>/evidence/mvp-owner-decision.md --json
```

Approval writes require an explicit `--thread-id` exactly matching this task's stored
Socrates claim; read-only `--preview` does not. The id is not inferred from memory or
`--chat-reference`, which identifies the owner decision's source, not the calling chat.
This compares a caller-supplied id with the stored claim; it does not independently
authenticate the current Codex Desktop chat.

The existing memory `records` table stores this agent-attested approval, bound to the
task id, authoritative scope path, structured contract/canonical digest, and exact
decision-artifact digest. It does not authenticate the owner's identity independently.
Prose in session state cannot substitute for it.
Missing or stale approval rejects discovery closure/skip, subsequent lifecycle
transitions, and planning request submission/dispatch without advancing the task.
Editorial spec edits or spec-revision increments do not revoke MVP approval. Contract
changes require an explicit owner decision covering the new contract, not necessarily
a new question. Decision evidence is still byte-bound; changing it requires a new
attestation backed by the exact decision, not an automatic refresh.
Legacy full-spec-only approvals do not authorize a newly populated contract.
For an existing task, create `mvp-scope.json` from its agreed MVP, preview it, and attest
the exact prior explicit decision only if it really matches; otherwise resolve the
changed contract with the owner. There is no database migration or automatic conversion.
MVP approval never replaces the ordinary Kepler/reviewed-plan implementation approval.

New Product Plan requests must name this task's authoritative `mvp-scope.json` as
`scope_artifact` and the same task/session id. Enqueue internally pins the approved
scope digest without adding a public request input. After changed-scope approval,
old pinned or legacy unpinned queued requests still cannot dispatch. Socrates replaces
them using a fresh idempotency key and the current approval; no second owner approval
is needed. `memory pending-requests` and restore retain the old rows and add a bounded
`dispatch_guard` only for affected pending Plan requests: `state` (`obsolete` or
`blocked`), `reason`, and `recommended_action`. An obsolete request recommends
`replace-plan-request`; a missing decision recommends `record-exact-owner-decision`;
an unavailable contract recommends `inspect-mvp-scope-preview`. This is a read-only
diagnostic, not a new database status. Unaffected request output shapes are unchanged.
Already-dispatched work is not cancelled or restarted by this queued-request guard.

## Socrates and task specifications

| Command | Prerequisites and state change | Typical next step |
| --- | --- | --- |
| `socrates claim <project> --session <id> --thread-id <id>` | Prepared task; records its separate chat claim. | Read the durable continuation. |
| `socrates approve-mvp <project> --session <id> --preview` | New Product on Codex; reads structured MVP scope and canonical digest. Without `--preview`, requires explicit `--thread-id` matching this task's claimed Socrates chat, matching `--reviewed-scope-sha256`, decision source and task-local evidence; appends an approval record. | Close discovery through the ordinary step command; normal implementation gates still apply. |
| `socrates step <project> --session <id> --step <step> --status <status>` | Claimed chat; advances a checklist step. Closing requires existing evidence and a reason. | Follow the returned continuation. |
| `socrates diagnose <project> --session <id>` | Bound project and existing session; reads state and Guard outcomes only. | Follow the reported next action. |
| `socrates resolve-guard <project> ...` | Claimed task and existing blocked or escalated Guard; records owner direction and evidence. | Resume the preserved step. |
| `socrates archive <project> ...` | Completed eligible task; moves its package to the recoverable archive. | Route the next task. |
| `socrates signal <project> ...` | Bound project; records a minimal project-local behavioural signal. | Review it in a future retrospective. |
| `spec create <project> ...` | Bound project; compatibility task-creation entry. | Claim the separate Socrates chat. |
| `spec validate <project> <task-id>` | Reads a local package. | Correct missing or malformed artifacts. |
| `spec readiness <project> <task-id>` | Reads the package and current approval. | Resolve reported evidence or approval gaps. |
| `spec approve <project> <task-id> --preview` | Current Kepler advice; reads the exact package and digest. Without `--preview`, terminal confirmation writes approval. | Present the reviewed package. |
| `spec attest-chat-approval <project> <task-id> ...` | Exact reviewed package and explicit owner chat decision; records an agent assertion, not independently authenticated identity. | Recheck readiness. |
| `spec archive <project> <task-id> --reason <reason>` | Valid package; moves it to the local archive. For lifecycle close-out, use `socrates archive`. | Verify the archive record. |

### Project journal and release notes

Before the final lifecycle transition completes, Socrates records factual changes
and check outcomes in `close-out.json` in the task package. Use the
`schemas/close-out-facts.schema.json` contract. All evidence references in the facts
file are relative to the package.

```json
{
  "schema_version": 1,
  "changes": [
    {"summary": "Added a report filter", "evidence": ["evidence/implementation.md"]}
  ],
  "checks": [
    {"name": "Unit suite", "outcome": "skipped", "reason": "Not requested", "evidence": []}
  ]
}
```

Use `passed` and `failed` with a reference to the observed result. Use `skipped`
or `unknown` with a reason when execution or its outcome cannot be established.
Fabric validates evidence paths and records their digests. Invalid or missing
facts prevent completion and can be corrected before retrying. A task's entry
survives archive and includes only locally verified specialist contributions.

Run `project journal <project> --json` to read the captured entries. To assemble
notes, run `project release-notes <project> --version 1.2.0 --task first-task --task second-task`.
The operation writes one local file at
`.agent-fabric/release-notes/whats-new-1.2.0.md`. Select each included task
explicitly. Tasks completed before journal capture was available can be viewed
through their existing history and are ineligible for this operation.

Versions use 1–64 ASCII letters and digits, with optional dot or hyphen separators
between groups. Filenames and headers use the lowercase version. The command
requires a filesystem supporting atomic hard-link creation. Identical input can
be replayed. An existing file with different bytes produces a conflict. Closing a
task records its journal entry. Creating release notes and publishing them are
separate actions.

## Memory, Guards and Harness

`memory init` writes project-local memory; `memory restore`, `memory quarantine`,
`memory pending-requests` and `memory pending-results` inspect local state. They take a
project, with a session identifier where shown by `--help`.

Specialists hand off a validated delegation-result envelope with
`memory submit-result <project> --result <json> --json`. The command enqueues
the result for its matching dispatched request. Socrates manages the queue with
`socrates submit-request <project> --session <id> --thread-id <id> --request <json>`,
`socrates dispatch-request <project> --session <id> --thread-id <id> --key <request-key>`,
and `socrates acknowledge-result <project> --session <id> --thread-id <id> --key <result-key>`.
These commands require the session's claimed thread ID. The ID is checked against
project-local state and does not independently authenticate the calling client.

`guards failure` requires a claimed task, a declared Guard and an existing evidence
artifact. It records the result and trace; it does not itself retry. Follow the returned
`retry`, `block` or `escalate` outcome.

| Harness command | Prerequisites and state change | Typical next step |
| --- | --- | --- |
| `resume <project> <task-id>` / `health <project>` | Read task snapshot or health; no project command runs. | Inspect missing evidence or configuration. |
| `checkpoint <project> --session <id> --gate <gate> --evidence <json>` | Bound project; validates labels and appends an audit trace, not proof of work. | Inspect the result. |
| `retrospective-input <project>` / `review <project>` | Bound project; reads signals after the local cursor. | Investigate the evidence and obtain review. |
| `maintenance-digest <project> --candidate <file>` | Bound project and local candidate; returns a digest without approving or changing it. | Bind the digest into the task spec before review and owner decision. |
| `maintenance-preview <project> --task-id <id> --candidate <file>` | Approved task, enabled policy and capability; read-only. | Inspect candidate, scope and evidence. |
| `maintenance-apply <project> --task-id <id> --candidate <file>` | Claimed implementation step, approved candidate digest, policy and preimage checks; writes one supported configuration file. | Review result and preserve any conflict. |
| `maintenance-inspect <project> --candidate-sha256 <digest>` | Reads a journal and saved preimage; does not restore or change files. | Review the result; preserve and resolve a conflict. |
| `close-retrospective <project> ...` | Existing report, Kepler and owner-decision evidence and unchanged snapshot; advances the local cursor. | Start the next signal window. |

## Installation and project binding

`distribution home` and `distribution adapter-manifest <client>` read installation
locations and adapter contracts. The following mutations should first be run with
`--preview`; inspect the shown paths and requirements before omitting that option:

| Command | Effect | Typical next step |
| --- | --- | --- |
| `distribution install-release <source>` | Installs a new immutable version in the selected Fabric home. JSON preview includes a source digest; cross-version installation requires it as `--expected-source-sha256`. | Preview client delivery. |
| `distribution bind-project <project> --release <version> --client <client>` | Binds the selected project to an installed release. | Inspect `project context`. |
| `distribution update-project <project> --release <version>` | Backs up and updates a binding after required local memory migration. | Verify the resulting context. |
| `distribution repair-project-update <project>` | Resumes a journaled interrupted project update. | Verify project status. |
| `distribution rollback-project <project>` | Restores a compatible project binding backup. | Verify binding and memory compatibility. |
| `distribution enable-client <client>` | Enables the selected user-level managed adapter. | Verify client entry and loading. |
| `distribution rollback-client <client>` / `uninstall-client <client>` | Restores or removes only installer-owned client artifacts. | Inspect client delivery state. |
| `distribution enable-codex-skills` / `disable-codex-skills` | Adds or removes Fabric-owned direct skill links. | Verify the selected client surface. |
| `project init <project> --client <client>` | Creates a binding and project-owned state; preview first. | Inspect `project context`. |
| `project status <project>` / `context <project>` | Read binding status or pinned contract paths. | Initialize only on explicit request or enter work. |
| `project command-preview <project> <name>` | Resolves a declared command after host checks; it does not execute it. | Decide whether the declared action is authorized. |

The Codex plugin ships New Product. The project-only runtime includes the same
skill in its pinned release, and the optional project adapter links it into the
project's `.agents/skills`. Legacy direct user-level Codex skill links retain their
five-name registry. Starting or restoring a project task makes no adapter changes.

`bootstrap bash` reports an installation plan; `--install` explicitly applies it.
`secret prompt <project> --destination <relative-path> --label <label> --preview`
checks the destination without accepting a secret. Without `--preview`, it uses the
declared hidden terminal entry; never put a secret in an argument or chat.
