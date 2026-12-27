# Plan — Restore task metadata and establish the project Root

## Analysis

This is planned work spanning task package recovery, project-level Root routing,
and durable chat transfer. The three slices share one constraint: the exact
project and chat identities must be evidenced, while existing task memory and
approval state remain authoritative. Root creation needs an actual client-side
capability. The generic Fabric runtime must report unsupported capability rather
than infer an identity or promise delivery.

## Architecture

- Keep manifest reconstruction in the existing task-spec/entrypoint layer. A
  read-only preview will collect candidate values with provenance, source
  hashes, conflicts, and unknowns. Apply will require the exact current preview,
  require all schema fields to be supported by exact existing evidence or an
  explicit, separately attributed owner-supplied value, recheck that the file
  remains absent, and create only `task.json`. If a field is unresolved, the
  preview reports it and application stays blocked. Owner-supplied values may
  resolve a field only when existing sources do not conflict. A conflict stays
  blocked pending additional evidence. It will not touch SQLite, approvals, or
  other task files.
- Recovery examines the exact task package, its reliable Git/archive versions,
  and the existing session/lifecycle records. It presents source values without
  silently merging competing history. An exact historical `task.json` is
  strongest provenance for its former contents. Package location, document
  headings, memory title/status, and workflow files may support other fields,
  but work class, tracker data, or revisions that remain unsupported stay
  unknown. The preview identifies the evidence for each proposal.
- Add a project Root identity record to existing project-local memory storage,
  separate from `fabric-binding.json`, the project profile, and tracked task
  documents. Use a client-keyed project-level record in the private local
  database, with an idempotent schema migration, distinct from task-scoped
  Socrates chat claims. Store only project/client/thread identity, verification
  and receipt references, and timestamps. Do not store chat transcripts or copy
  identity into tracked task artifacts. Discovery returns only an exact
  recorded identity that is corroborated by the selected client's
  identity surface. Do not select a Root by title, project path alone, or a
  recent-thread list. A missing identity produces a structured host request
  containing the selected client, exact project reference, task ID, and one of
  `find-root`, `create-root`, or `deliver-task`. The host result must include the
  request ID, outcome (`found`, `created`, `delivered`, `ambiguous`, or
  `unsupported`), exact project and client, actual thread ID when applicable,
  and a receipt reference. A host that cannot list, create, or read back a real
  thread returns `unsupported`. Ambiguous candidates stop without creating a
  replacement. A project-local record is finalized only after the host returns
  the actual ID and readback confirms that the exact task reached that chat and
  was acknowledged. The Root then follows the existing separate-Socrates chat
  handoff.
- Update the existing Socrates transfer gate to admit an explicitly selected
  client that is actually in a single-client binding, and to permit a null
  legacy source client only with an explicit preview-bound source-client
  verification that resolves to the destination's bound client. A stored
  source client remains authoritative. Preserve transaction boundaries, exact
  preview hash, source quiescence, source and destination identity verification,
  idempotency, lifecycle/approval state, and old-chat fencing. Existing
  dual-client handoff stays unchanged.
- Keep host capability checks at the client boundary. The current host exposes
  verified thread listing, creation, and reading for the selected client. It
  does not expose equivalent operations for the other bound client, so the
  implementation must expose a clear unsupported path unless a repository
  adapter supplies a documented capability.
- Root identity must not be selected by title or a recent-thread limit. If the
  exact saved ID cannot be read back in the correct project, or search results
  leave duplicate or conflicting candidates, return an ambiguity result and do
  not create a replacement.

## Implementation

1. Add recovery evidence types and a preview/apply path, with schema and
   provenance checks. Add focused regressions for exact restoration, conflicts,
   unknown required fields, changed evidence, and a manifest that appears after
   preview.
2. Add the structured Root host request/result contract and private local Root
   identity record and schema migration. Route an incoming task to an exact
   existing Root or create request. Add tests for old-database migration,
   verified reuse, unknown and conflicting identities, successful host receipt,
   duplicate prevention, and unsupported clients. Document the host identity
   and delivery evidence.
3. Extend the same-client transfer gate for single-client bindings and null or
   matching saved source client. For a null client, bind explicit source-client
   verification to the exact preview. Add positive and negative legacy/same-
   client transfer tests while retaining the existing dual-client tests.
4. Update user-facing workflow and CLI documentation, and record each slice in
   its own commit on this single task branch. Review the complete branch diff
   independently against the acceptance criteria.

## Validation

- Do not run tests during planning or implementation. Wait for an explicit
  validation phase.
- After that authorization, run only focused tests for task recovery, Root
  routing/capability handling, and transfer behavior. Candidate files are
  `tests/test_task_specs.py`,
  `tests/test_task_lifecycle_and_guards.py`, and
  `tests/test_codex_project.py`, with exact new test names selected after
  implementation. Do not run the full suite.
- Run schema/package validation and read-only CLI previews only where they do
  not alter claims, memory, bindings, or other task state.
- Have an independent reviewer inspect the complete branch diff and report any
  findings before close-out.
