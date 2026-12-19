# Final validation matrix

This is the single runtime-validation gate for AI Agent Fabric. The project owner opened
it on 2026-10-10. The isolated Windows/Git-Bash row is recorded in the active task
package; this matrix remains the procedure for each still-unavailable host or delivery
variant. A completed row is evidence only for that exact host and client surface.

## Validated release scope

On 2026-10-10, the owner accepted Windows with Git Bash as the validation scope for
the current release. Native Linux and WSL rows are explicitly deferred, not substituted
by Windows and not marked passed. They remain required procedures before any future
release claims those host rows.

## Isolation rules

- Use a disposable Fabric home and disposable target repository for every row.
- Do not write to an existing user's client configuration, project profile, memory,
  task package, tracker, or secret store.
- Record the exact executable path and `--version` output from the client preflight.
  If a vendor release or its documented instruction surface has changed since the
  adapter evidence review, stop that row and re-review the adapter before claiming
  compatibility.
- A missing client or unavailable host is `unsupported`, not a passing row and not a
  reason to substitute another shell or client.
- No tracker credentials, remote updates, task execution, or secret entry are part of
  this matrix.
- Run the repository test suite through `python scripts/run-tests.py`, not a shell
  assignment such as `PYTHONPATH=src ...`. The runner establishes the source path in
  Python itself, so a Windows host with unavailable WSL is not forced through a Bash
  launcher for a Python-only check.

### Bounded multi-client source batch

Run the approved checks from the trusted Fabric source checkout:

```text
python -B scripts/run-tests.py --batch multi-client --output-dir <local-dir> --timeout 90
python -B scripts/run-tests.py --rerun <previous-summary.json> --output-dir <local-dir> --timeout 90
```

The output directory must already exist. Use a local location outside tracked
source. The runner only executes built-in check groups, with up to two checks
running at a time. It does not execute commands from a project profile. The
batch deadline is shared, and snapshot export checks wait for a successful
Command Center snapshot contract check. A timeout or missing executable is
reported, not treated as a pass.

The versioned JSON summary includes statuses, counts when reported by the test
runner, exit codes, elapsed time, and local log paths. Full output is retained in
the per-run directory. A focused rerun from the same checkout retries failed or
blocked groups; passed groups are marked `reused`, not executed again. A focused
rerun is not a fresh pass of the entire batch, and neither mode substitutes for
actual Codex and Copilot client acceptance.

## Host rows

Run the common lifecycle for each available host:

| Host | Required shell evidence | Expected result |
|---|---|---|
| Windows with Git Bash | Detector identifies `windows` and a runnable Git Bash path. | Bash profile commands may be resolved; no PowerShell command is generated. |
| WSL | Detector identifies `wsl` and its runnable Bash path. | Linux-style Bash is selected without treating WSL as native Windows. |
| Linux | Detector identifies `linux` and a runnable Bash path. | Linux-style Bash is selected. |
| Any host with no Bash | Detector reports no Bash path. | Bash command preview and secret entry fail closed; bootstrap gives only its host-appropriate installation plan. |

On Windows, test the resolver while `WindowsApps\\bash.exe` is present as well as when
it is absent. A runnable Git Bash must win; a WSL launcher is not treated as a Bash
runtime merely because it appears first in `PATH`.

For each host, verify only these lifecycle operations in order:

1. Install a disposable versioned release and verify its manifest/file integrity.
2. Run read-only `project status` against a fresh repository; it must remain `unbound`
   and create nothing.
3. Inspect `project init --preview`; every proposed project path must be below the
   target repository.
4. Bind the target explicitly, then verify `project status` is `bound` and
   `project context` lists contracts but not memory, tasks, or secret paths.
5. Exercise a release update preview, client update preview, rollback preview, and
   uninstall preview. Apply mutations only in disposable directories and check that
   each ownership record restores or removes only artifacts it owns.
6. Confirm a malformed profile, linked `.agent-fabric` directory, or external contract
   symlink produces controlled `invalid`/error status without a write outside the
   target.

## Project-only checks

Use a disposable target for each approved validation case. Preview and apply the
runtime install with reviewed source. Verify the pinned launcher and immutable release
through `project context`. Where native links are available, separately preview and
apply the Codex adapter and inspect `project codex-status`.

For Git cases, compare status, index and tracked contract bytes before and after
the runtime and adapter stages. Check that generated paths are effectively ignored,
unrelated paths retain their original visibility, and preexisting local ignore rules
are preserved. Exercise an existing project-only installation through the Git cleanup
preview and verify that its binding, release, memory and task packages stay intact.
Cover preexisting exclusions, tracked or staged generated artifacts, stale previews,
conflicting rules, linked worktrees, submodules and non-Git targets. Record results
per layout. Use the [live Desktop procedure](using-fabric.md#project-local-codex-next-machine-validation)
for actual discovery and claim/restore evidence.

## User-level release delivery chain

Before declaring a user-level Fabric release delivered, verify this complete ordered chain. A
passing source test suite is necessary but does not replace any delivery check.

```text
committed source revision
  -> immutable release manifest and release adapter bootstrap
  -> stable Fabric-home adapter bootstrap
  -> managed client entry point
  -> each explicitly updated project's binding and context
```

For the selected release and client, record the following non-secret evidence:

1. **Source identity:** the committed revision and the version declared by
   `pyproject.toml` match the release being installed.
2. **Immutable artifact:** the release exists under
   `<fabric-home>/releases/<version>/`, and its manifest validates every declared
   file, including `adapters/<client>/bootstrap.md`.
3. **Stable bootstrap:** compare SHA-256 for the release bootstrap and
   `<fabric-home>/adapters/<client>/bootstrap.md`; they must be byte-for-byte equal.
4. **Managed client entry:** when the client adapter is enabled, verify its
   installer-owned entry still references the stable bootstrap and has not been
   externally replaced. If the adapter is not enabled, record that as an unverified
   client-delivery row, not as a successful global-entry check.
5. **Project boundary:** for each project the owner explicitly updates, run
   `project context <project> --json`; both `release` and `current_release` must equal
   the selected version, and the returned contract paths must resolve below that
   immutable release. Do not infer that other projects updated merely because the
   global current release changed.

Any mismatch is a delivery failure. Do not claim the release is active, do not treat
its rules as globally applied, and do not update further project bindings from that
release. Preserve the immutable artifact for diagnosis, correct the source, then ship
a new version through preview and repeat this entire chain. Never overwrite an existing
immutable release or manually edit the stable bootstrap to conceal the mismatch.

## Client rows

The selected delivery method is part of the row. A version string observed by
preflight is evidence for that specific execution, not a permanent compatibility
promise.

| Client surface | Required delivery check | Expected loading boundary |
|---|---|---|
| Codex local runtime | Test the declared wrapper and, where the host permits it, the reversible symlink. | User-level bootstrap supplies only the global contract; applicable repository instructions refine it; Fabric project overlay is reached only after read-only bound-project context. |
| Copilot CLI | Test the declared wrapper and, where the host permits it, the reversible symlink. | Applicable user, repository, agent, and path instructions are combined. The Fabric bootstrap must therefore remain non-conflicting and must not claim precedence. |
| Claude Code | Test the managed `@` import and the wrapper fallback. | User and project `CLAUDE.md` layers are additive. The imported bootstrap must not overwrite project rules or use an external import created by the repository. |

For every client row, run preflight first. If it cannot inspect that client executable
or the client no longer exposes the documented instruction surface, the row stops as
unsupported. Do not force a generic adapter, add a native instruction file to the
repository, or enable a hook to compensate.

## Hooks and Harness

The Codex adapter declares a plugin-owned, read-only `SessionStart` hook; Copilot and
Claude adapters do not declare an installed Fabric hook. Validate the launcher-based
Harness flow: signal -> retrospective input -> Kepler/human artifacts -> close
retrospective. The cursor must remain project-local and leave later signals for the next
run. Test the Codex hook separately for the selected client version and trust state;
an untested client or host row remains unverified.

## Completion record

Save one non-secret report per executed matrix row under the validation task package:
host kind, client surface, exact preflight version output, delivery method, paths
mutated, results for each lifecycle operation, and any unsupported/blocked reason.
Kepler reviews the report for scope and evidence before the owner decides whether the
release is ready.
