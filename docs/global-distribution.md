# Global Fabric distribution and project binding

## Decision

In the global mode, AI Agent Fabric is installed once as a versioned user-level distribution. It provides
the common agent structure for every project: the canonical role profiles, shared
memory protocol, workflow rules, schemas, and client renderers. A project is bound to
that installation but keeps every project-specific fact in its own repository.

This global mode is a two-layer system. The separate, explicit runtime-only project
installer is described below; it does not activate a project client adapter.

```text
user-level Fabric release
  -> client bootstrap for a selected client
  -> project binding and local profile
  -> task package and project-local memory
```

## Ownership and precedence

| Layer | Owns | May change |
|---|---|---|
| Global Fabric release | Canonical roles, portable workflow, schemas, shared policy, client renderers | Only a Fabric update |
| Client bootstrap | Finds the active Fabric release and then the current project binding | Only the selected client adapter |
| Project binding | Selected Fabric release, enabled packs, selected client, project profile location | A project installer or explicit update |
| Project profile | Commands, paths, integrations, tracker rules, model mapping, local policy | The project owner |
| Task package | Scope, specification, plan, opponent verdict, task state and evidence | The approved task workflow |

The project layer may refine a global rule only where that rule declares a project
configuration point. It cannot disable universal safety rules, reinterpret a role, or
make global memory contain project facts.

Client products do not have one universal precedence rule. Every adapter declares a
`loading.mode`: `ordered` only when the client documents an order, `combined` when it
merges applicable files without a general priority rule, and `additive` when all
applicable layers contribute context. Its `loading.sequence` describes the Fabric
layers that participate; it is not a fabricated conflict-resolution rule. Codex is
currently `ordered` (global bootstrap, then repository instructions). Copilot CLI is
`combined`, so Fabric bootstrap and local overlay must not contradict one another.
Claude Code is `additive`, so its global and project `CLAUDE.md` layers likewise must
remain compatible. Client-specific behaviour is never inferred from a directory name
alone.

## Release layout

The default user-level Fabric home is platform-specific and may be explicitly
overridden at installation time:

| Host | Default Fabric home | Rationale |
|---|---|---|
| Windows | `%LOCALAPPDATA%\\AI-Agent-Fabric` | Per-user mutable application data; no administrator access or source checkout required |
| Linux / WSL | `${XDG_DATA_HOME:-~/.local/share}/ai-agent-fabric` | Per-user application-data convention |

The source checkout is never used in place as a runtime installation. The development repository
remains separate from the user-level installer, which creates releases in the Fabric
home.

For first installation or a specifically reviewed cross-version bootstrap, the source
checkout provides `python scripts/run-fabric.py`. This helper adds that checkout's
`src/` directory to its own Python process. The installed global launcher remains the
normal entry point after a user-level installation.

Cross-version installer behavior must be verified before upgrading. The 0.1.29
installer generates contracts and selects assets from its own runtime, so using it
directly with 0.1.30 source can produce a mixed package without Metis or the CLI guide.
For that one transition, the owner-directed recovery uses the reviewed 0.1.30 source
installer after a preview, then verifies the installed registry, bootstrap and manifest
before updating any project binding. It does not overwrite an existing immutable release.
From 0.1.30 onward, the installed launcher reads a declarative source file list for
preview without executing the target source. For cross-version installation it checks
the source digest from that preview and delegates the actual installation to the
explicitly selected source's versioned installer in a separate Python process. If the
source declaration or structured handoff is unsupported, the operation fails rather
than publishing a mixed release. Choose trusted source code: digest checking detects a
change since review but does not sandbox the installer. The preview includes managed
skill paths and the optional existing Codex skill-ownership record; the latter is
updated only when a valid existing record requires it.

```text
<fabric-home>/
  bin/
    ai-agent-fabric              # one global launcher for the active release
  adapters/
    <client>/bootstrap.md        # stable client target, refreshed on Fabric update
  releases/<version>/
    core/
    bin/ai-agent-fabric
    adapters/
      <client>/adapter-manifest.json
      <client>/bootstrap.md
    schemas/
    release-manifest.json
  installation.json
```

`installation.json` records the managed current release for newly bound projects.
Existing projects pin a compatible release in their own binding file rather than
silently changing when that current-release record advances. A filesystem link is not
required for release selection, which keeps this behaviour portable on Windows.

No project profile, task package, memory database, tracker setting, credential, or
project command is stored in this global distribution.

## Project binding

Each bound repository owns `.agent-fabric/fabric-binding.json`:

```json
{
  "schema_version": 1,
  "fabric_release": "1.0.0",
  "client": "codex",
  "profile": ".agent-fabric/profile.json",
  "project_overlay": ".agent-fabric/project-overlay.md",
  "enabled_packs": []
}
```

The binding is the only durable relationship between a repository and the central
Fabric. `profile.json`, `memory.db`, `docs/specs/`, and client-local project wrappers
remain in the repository.

### Version-control policy for project state

Git tracks files, not empty directories. A bound project's reproducible Fabric
configuration is therefore committed with that project: `.agent-fabric/fabric-binding.json`,
`.agent-fabric/profile.json`, `.agent-fabric/project-overlay.md`, and declared
configuration under `.agent-fabric/config/`. Durable task packages and their review
evidence under `docs/specs/` are also project source material and are committed.

Local operational state is not committed: `.agent-fabric/memory.db` and its SQLite
sidecars, `.agent-fabric/harness/`, and `.agent-fabric/backups/`. These files contain
machine-local runtime history, retrospective traces, or recoverable update copies;
use the repository's reviewed ignore policy for these artifacts. Initializing or updating a project
may create both categories, but only the reproducible configuration and task artifacts
belong in version control.

## Installation modes

| Mode | Purpose | Writes |
|---|---|---|
| `distribution install-release` | Install a versioned common Fabric release | Only the chosen Fabric home |
| `distribution enable-client` | Connect a client’s user-level entry point to the selected release | Only the explicitly approved client configuration location and installer manifest |
| `project init` | Create a project overlay and pin a release | Only the target repository |
| `project install` | Install a pinned local runtime in a fresh target or reuse compatible existing contracts | Generated project state, any new contracts and applicable Git-local exclusions |
| `project codex-install` | Add the optional local Codex adapter through the pinned launcher | Project links, adapter receipts and applicable Git-local exclusions |
| `project git-cleanup` | Apply reviewed exclusions to a validated existing project-only installation | Applicable Git-local exclusions |
| `distribution update-project` | Move one project to a reviewed compatible release | Only its binding and declared migration artifacts |
| `distribution rollback-project` | Restore a reviewed previous project binding | Only its binding and a new recoverable backup |
| `distribution rollback-client` | Restore the preceding installer-owned client artifact | Only the selected client entry point and its ownership record |
| `distribution uninstall-client` | Remove an adapter owned by this installer | Only manifest-owned client artifacts |

No command may switch from project installation or binding to user-level installation implicitly.
These operations have separate previews. The user-level lifecycle uses ownership
records and backups for supported replacement, rollback and uninstall.

`<fabric-home>/bin/ai-agent-fabric` is the single global Bash launcher. It reads the
current release from `installation.json` and delegates to that release's immutable
launcher. The client bootstrap names this global launcher; this rule describes user-level mode only.
A project path in global mode selects project-owned context: its
binding, local memory, task packages, specs, and Harness trace. The immutable launcher
sets its own `AI_AGENT_FABRIC_HOME` and `PYTHONPATH`, then selects `python3`, with
`python` as a fallback, choosing the first interpreter that is Python 3.10 or newer.
It disables Python bytecode writing so normal use cannot mutate the immutable release
tree.

The client entry point likewise targets `<fabric-home>/adapters/<client>/bootstrap.md`,
not a file inside a versioned release. Installing an update refreshes that stable
bootstrap and the global launcher together. Existing client links therefore pick up the
active shared Fabric while each project remains pinned through its own binding.

## Links, imports, and wrappers

The following client-delivery mechanisms belong to the user-level distribution.
Project-only installation does not invoke them.

A client adapter declares one of four supported delivery methods for every client
surface:

- `symlink`: a standard client location links to a Fabric-managed artifact;
- `import`: a client-supported instruction import refers to the installed Fabric;
- `wrapper`: a small generated client file delegates to the selected release;
- `unsupported`: the installer does not guess a mechanism.

Symlinks are valid delivery mechanisms, not a global prohibition. The installer records
their source, destination, owner, and release in its manifest. It never replaces a
user-owned link or file. A symlink for an agent adapter does not grant a project access
to another project's profile, memory, tasks, or credentials.

### Windows permission prompt for a symlink

Before requesting a Windows UAC confirmation, the installer preview must show a plain
language permission notice. It names the one client-entry file that will become a
symbolic link and its Fabric bootstrap target, and explains that Windows may require
this permission to create a native NTFS link. It must also say that the request does
not grant the Fabric access to the project, its secrets, or unrelated user files.

UAC is Windows' **User Account Control** prompt: it asks the signed-in person whether
to run this narrowly scoped operation with administrator-level rights. A “raised” or
“elevated” PowerShell is simply a PowerShell process launched after that confirmation.
Those rights are used only to create the declared link. Cancelling leaves the client
configuration unchanged. A user can instead choose the declared `wrapper` delivery
method; the installer must never silently replace a requested link with a wrapper or a
Git-Bash compatibility link.

The command deliberately requires two explicit choices for this path: first select
`--method symlink`, then add `--elevate`. Before it sends the UAC request, it prints
the permission notice from the preview. Without `--elevate`, a Windows `1314` result
stops the installation and tells the user to review the preview; it never requests UAC
unexpectedly. Programmatic callers must likewise show and acknowledge the preview's
`windows_elevation_notice` before enabling elevation; the public API rejects an
unacknowledged request. The elevated child is the trusted System32 PowerShell resolved
by Windows itself, never a `powershell.exe` found through `PATH` or the working
directory. The same explicit notice and `--elevate` choice apply to
`distribution rollback-client` when restoring an installer-owned native link.

Binding paths are resolved before use and must remain below the resolved project root.
Thus a project-owned profile or overlay cannot use a link to escape into another
project or user-level state; this restriction does not apply to the explicitly declared
client-adapter link itself. The `.agent-fabric` state directory and all of its internal
state parents reject symbolic links outright, so bindings, memory, Harness records,
updates, and configuration cannot be redirected outside the selected project.

Secret storage is separate from adapter delivery: a project profile explicitly declares
only a project-local secret destination. External credential stores are not part of the
baseline and require a separately designed project integration.

## Project-only runtime

`project install <target> --source <source> --client codex` is an explicit alternative
to installing a user-level runtime. Run the selected source's own
`python -I -S -B scripts/run-fabric.py`, first with `--preview --json`, then with
`--apply --expected-preview-sha256 <preview_sha256> --json`.
No default source, global release lookup, cross-source subprocess, download, or
system-temporary staging is used. Source must be reviewed and trusted; a digest is
change detection, not a signature or a sandbox.

```text
<existing-target>/.agent-fabric/
  project-installation.json       # project-runtime ownership; client_activation: none
  fabric-binding.json             # existing binding schema, pinned local release
  profile.json
  project-overlay.md
  config/
  memory.db
  runtime/
    installation.json             # existing registry schema, local home only
    bin/ai-agent-fabric.py          # pinned, isolated Python launcher
    releases/<version>/
      src/
      core/
      schemas/
      docs/
      release-manifest.json
```

Runtime source, contracts, schemas and documentation are copied. The release also
retains the Bash secret-entry helper, the governed project-entry and New Product
skills and generated dormant Codex persona TOMLs. It omits global client delivery, plugins,
hooks, legacy global workflow skills, source installer scripts and global launchers.
No repository-native instruction file or user/global client file
is written. `project context` reports `adapter_manifest: null` and
`client_activation: none`; no Codex Desktop compatibility or automatic chat handoff
is claimed.

### Optional project adapter stage

After runtime installation, `project codex-install` has its own read-only preview and
explicit digest-bound apply. The scoped launcher installs individual persona files
and creates two relative native symlinks:

```text
.codex/agents/<persona>.toml
.agents/skills/agent-fabric-project
  -> ../../.agent-fabric/runtime/releases/<version>/skills/project-entry
.agents/skills/agent-fabric-new-product
  -> ../../.agent-fabric/runtime/releases/<version>/skills/new-product
.agent-fabric/codex-project-installation.json
```

Personas are `socrates`, `aristotle`, `plato`, `kepler`, `heracles`, `athena`,
`euclid`, `metis`. Generation happens during runtime planning, before immutable
manifest hashing, not during client activation. The adapter stage never modifies
the release, runtime ownership, binding or task memory.

Existing `.codex` configuration, instructions and unrelated agents remain untouched.
An existing ordinary persona file is backed up under a unique `.user-backup.N` name
before replacement, and the result lists backup paths. Existing unrelated
`.agents/skills` entries remain untouched, and parents must be ordinary directories.
A pending record and per-step intent/completion journal are written around changes.
After an interruption use `project codex-recover <project> --preview --json`, then
apply its digest with `--apply --expected-preview-sha256 <digest>`. Recovery verifies
completed object identities and stops for inspection if a step has an ambiguous result
or an observed object has changed. There is no junction or elevation fallback.

For an intact legacy adapter using the directory link, use the trusted source runner's
`project codex-migrate <project> --preview --json`, then apply the reviewed digest
with `--apply --expected-preview-sha256 <digest> --offline-confirmed`. Close clients
before apply. An interrupted migration has its own `project codex-migration-recover`
preview and `--repair` or `--rollback` actions. A damaged release or ambiguous Git
ownership requires inspection rather than automatic migration.
The Git visibility check covers representative foreign-agent names and concrete
numeric backup names for each Fabric persona. Positive wildcard ignore rules in
applicable local, Git metadata or global ignore files require owner reconciliation:
future user filenames are unconstrained, so the check cannot safely infer that a
wildcard is irrelevant. This can require reconciliation for an unrelated rule.
The check cannot prove every future filename visible under all Git configuration.
After migration, check the actual user files and backups with `git check-ignore`
and `git status` under the project's own Git rules.

Successful file installation means the expected agent files and native skill links
can be observed by the runtime. It does not attest app discovery or a separate Socrates
chat. Both Desktop discovery and claim/restore remain `unverified`. Root uses only
supported client capabilities to transfer to a real separate chat with its actual
Desktop thread ID and remains responsible for observing it. If identity or exact
reopening is unavailable, stop that handoff and report the limitation. No fictitious Desktop API or
native-subagent substitution is provided.

The local Python launcher verifies its embedded release-manifest digest and every
release file before importing runtime code. It rejects another target or `--home`,
all `distribution` and `bootstrap` commands, and `project init/install`. Environment
overrides cannot select a global home or another release. Ordinary user-level
installation, adapters and launchers retain their existing behaviour.

Preview enumerates project-relative files and directories, any preserved compatible
contracts, possible SQLite sidecars and the Git exclusion plan. Apply rechecks the
source snapshot, target identity and Git inputs before creating state. A
contract-only target must have compatible binding, profile, overlay and configuration
files. Existing generated paths and unsafe or ambiguous ownership are conflicts.
Installation creates generated files exclusively and preserves compatible
contracts byte for byte. Both runtime and adapter installation publish any new
Git exclusions after the final receipt is in place and ownership checks pass.
If Git publication fails after completion of the receipt, review a fresh
`project git-cleanup` preview against that installation. If the installation
is incomplete, inspect the remaining files and receipts before recovery.

### Project-only Git policy

At the root of a supported Git worktree, Fabric uses escaped, anchored rules
in Git's local `info/exclude`. The runtime inventory lists each generated file
under `.agent-fabric/runtime/` individually, plus its receipt, `memory.db` and
the exact `-journal`, `-wal` and `-shm` sidecars. The adapter inventory lists
individual generated persona paths, the two skill links and its pending and final receipts. These rules leave
unrelated files under the runtime directory, editable project contracts, task
packages, sibling skills and existing user changes subject to their prior Git
rules.

The preview accounts for existing effective rules, tracked and staged generated
paths, and the scope of the exclusion file. Existing effective rules can be reused.
A tracked or staged generated-state conflict, higher-precedence rule that prevents a safe exclusion,
or proposed change to a shared linked-worktree exclusion file stops the operation.
A supported submodule uses its own Git metadata. A non-Git target needs no exclusion
write. Fabric preserves existing exclusion bytes, tracked settings, the index and
tracked ignore files.

Owners of an intact earlier project-only installation can use the
[Git cleanup preview and apply](project-onboarding.md#git-cleanup-for-an-existing-project-only-installation)
from a trusted checkout implementing the command. Cleanup preserves the release,
binding, database and tasks in place. An edited launcher or tracked artifact
in the generated scope requires inspection. For an older pinned release, repeat
cleanup after installing its adapter if the previous cleanup covered the runtime alone.

## Update policy

These distribution update, rollback and repair operations apply to projects bound
to the user-level distribution. Project-only runtime updates use the separate
[source-runner update and recovery](#updating-a-project-only-runtime) lifecycle.
`project codex-uninstall` separately previews and removes the owned Codex adapter,
backing up locally modified persona files and preserving existing backups. This is
not a project runtime uninstall. Git cleanup is an independent operation that keeps
the same project-only release.

1. A new Fabric version is installed beside existing releases.
2. Its immutable release manifest declares the exact local-memory schema and minimum
   compatible schema for that release.
3. The manifest's current-release record can advance for new projects without moving
   existing bindings.
4. A project update previews profile, adapter, and exact source/target local-memory
   schema versions. It invokes the selected release's explicit memory migration before
   changing the binding; if migration fails, the binding remains untouched.
5. Local-memory migrations are forward-only. Historical result rows that cannot meet a
   newer contract are retained in a project-local quarantine table rather than being
   discarded. Binding rollback changes the pinned release only; it does not downgrade
   a migrated database.
6. Rollback validates the project-local binding and the retained target release, then
   restores the previous binding even if the current release has failed integrity.

This makes central improvements reusable while preventing an update of global agents
from silently changing an active project.

`project status` and the client-facing `project context` expose both the pinned
`release` and the global `current_release`. When they differ, `update_available` is
`true`. This is a visible prompt to review `distribution update-project --preview`,
not authorization to change the project automatically.

If an update is interrupted after its project database migration, Fabric retains a
project-local pending-update journal and binding backup. `project status` reports the
pending update as `update-pending`, which makes every Fabric-managed project write
ineligible until the issue is repaired. `distribution repair-project-update --preview`
shows the exact forward-only resume before `distribution repair-project-update` changes
anything. Binding and journal files are replaced atomically; if a torn binding is
detected, the repair path may restore only the journal's trusted project-local backup.
Rollback is blocked until that repair succeeds. Fabric never guesses that a migrated
database should be downgraded.

For a target release that supports maintenance policy, update preview also reports the
project-local policy disposition. An existing policy is preserved; an absent policy
remains absent and maintenance defaults to deny. Updating does not enable maintenance
or rewrite a project overlay. A project owner opts in separately.

## Updating a project-only runtime

An existing project-only installation, including release 0.1.31, is updated from
the **trusted source checkout of the target release**. The source digest detects
changes between preview and apply; it is not a signature and does not establish
the source's authenticity. Run the source checkout's Python entry with isolation,
not the installed legacy launcher:

```text
python -I -S -B scripts/run-fabric.py project update <project> --source . --preview --json
python -I -S -B scripts/run-fabric.py project update <project> --source . --apply --expected-preview-sha256 <digest> --offline-confirmed --json
```

Before applying, close all clients, processes and automation that can access this
project's Fabric runtime, local memory, or managed links. Keep them closed until
the update or recovery completes. Process inspection and SQLite exclusion detect
some conflicts; they cannot prevent a legacy process from starting after inspection.
The explicit offline confirmation is an operational precondition. The operation
checks ownership and compatibility, preserves project contracts and user files,
and updates only an already-installed owned Codex adapter. Desktop discovery and
claim/restore remain unverified. A project without that adapter does not acquire it.

If interrupted, preserve the journal and the same trusted source checkout. Preview
the observed state, then select forward repair or, only while the database still
matches the recorded pre-update state and the update is not committed, rollback:

```text
python -I -S -B scripts/run-fabric.py project recover <project> --source . --preview --json
python -I -S -B scripts/run-fabric.py project recover <project> --source . --repair --expected-preview-sha256 <digest> --offline-confirmed --json
python -I -S -B scripts/run-fabric.py project recover <project> --source . --rollback --expected-preview-sha256 <digest> --offline-confirmed --json
```

Recovery validates the old and new records and compares the SQLite logical state
with journaled pre/post digests. It lets SQLite itself handle a hot rollback journal;
it never restores an old database over later data. Rollback is refused after a
committed update or incompatible memory migration. Unexplained paths, changed
preimages, an existing Git exclusion lock, incomplete ownership evidence, and
unsupported process inspection require manual inspection rather than deletion.
In particular, a crash after a staged file is created but before its ownership
evidence is durable cannot be recovered automatically. A truncation to an exact
expected prefix is indistinguishable from interrupted writing; the offline window
must include recovery. The project-local update lock remains as an owned file after
completion, allowing operating-system locks to serialize later updates safely. If a
crash leaves only completed cleanup markers after the journal was removed, the same
recovery preview and repair operation verifies the installed runtime and removes
only those matching markers.

Linux process inspection requires an unfiltered `/proc` mounted at its root and the
initial host PID namespace. Filtered mounts, nested PID namespaces and ambiguous or
inaccessible visibility stop the operation; run it from an appropriate host context.
Process inspection remains a snapshot and does not replace the offline window.

## Client adapter decision record

Before enabling a client, its adapter must record:

- exact client surface and detected version/capabilities;
- supported user-level and repository-level instruction locations;
- actual loading mode and, where documented, order;
- supported delivery method and its fallback;
- whether external links or imports require user approval;
- how the adapter is updated, disabled, and removed.

The first implementations are Codex, Copilot, and Claude. A ChatGPT surface receives
an adapter only after its concrete local runtime and supported instruction mechanism
are identified.

For the end-to-end behaviour of a fresh or cloned repository, see
[project onboarding](project-onboarding.md).
