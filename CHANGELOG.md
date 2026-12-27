# Release history

Entries summarize changes in the repository by the version declared in
`pyproject.toml`. A source entry records code history. Use
`project context <project> --json` to check the version a particular project runs.

## 0.1.43 source

- Improved recovery of task metadata and routing through verified Root chats,
  including complete chat-history scans and verified same-client Socrates transfers.
- Clarified recovery evidence and owner values for task metadata changes.

## 0.1.39.dev1 source

- Clarified agent evidence, continuity, and proportional validation guidance,
  including proof-of-concept boundaries and documented risks.
- Embedded common workflow guidance in agent instructions for installed clients.
- Corrected update and rollback preview backup path templates and aligned the
  global skill inventory expectation with the project-only entry skill.

- In Copilot, Socrates supplies Fabric context to specialists and records their
  responses. Specialists no longer need to invoke the Fabric launcher.

## 0.1.39.dev0 source

- Added `launch copilot` and `launch codex` for opening a bound project's client
  without changing the binding or task state. `launch cloud` is reserved.

## 0.1.38 source

- Added project-local Codex and Copilot bindings sharing one memory and overlay.
- Added operator-confirmed task handoffs and per-task adapter visibility in Command Center.

## 0.1.37 source

- Added explicit task snapshot export and coordinated project update previews,
  including shared Git exclusion safeguards. Updates require an operator-managed
  offline window; automatic control of all clients is not provided.
- Kept research documents local for future releases. Earlier Git history remains public.

## 0.1.36 source

- Added an evidenced Guard retry abandonment path that preserves incident
  history, releases the matching lock and prevents retry reuse without
  recording a false success.

## 0.1.35 source

- Added a read-only observation view for multiple Fabric tasks and their
  Socrates chat bindings and workflow states.
- Documented Root responsibility for monitoring task chats and tracking
  decision delivery and acknowledgment, including client limitations.
- Added an evidenced successful Guard retry transition and schema migration
  that prevents older runtimes from writing upgraded memory.

## 0.1.34 source

- Added role-specific project overlay instructions while preserving common
  project guidance.
- Preserved existing Codex agents and configuration during project adapter
  installation, updates, and removal.

## 0.1.33 source

- Added a versioned, read-only project data contract for the future command
  center. Sources that cannot yet be read safely are reported as unsupported.
- Documented repository task goals, separate Socrates chats, progress reporting,
  and the single-branch Git workflow.

## 0.1.32 source

- Added task-scoped delegation of reviewed plan approval to Root and safe
  project-only updates with preview, offline confirmation, and recovery.

- Project-only installation and the optional Codex adapter plan local Git
  exclusions for generated artifacts. Compatible tracked contracts retain their
  bytes. Existing installations can preview a Git cleanup and keep their release,
  memory, tasks and binding.
- Setup and update documentation distinguishes user-level distribution from
  project-only installation. The standalone [New Product guide](docs/new-product.md)
  describes both Codex launch paths and their approval boundaries.

## 0.1.31 source

- Added project-local delegation CLI operations for Socrates to submit, dispatch and
  acknowledge requests and results, and for specialists to submit outbox results.
  Source revision `f74cc63`.
- Added completed-task journal entries from close-out facts and local versioned
  release notes assembled from explicitly selected tasks. Source revision `bab6745`.
  See [project journal and release notes](docs/cli.md#project-journal-and-release-notes).

## 0.1.30 source

- Added bounded project-local maintenance and declarative source inventories for
  the versioned release installer. Source revision `37a096b`.
- Added isolated project-only installation with a pinned launcher and a separate
  optional local Codex adapter. Source revision `76be905`.
- Integrated New Product discovery into the local Codex project adapter with a
  separate Socrates chat and explicit MVP approval. Source revision `1bb518e`.

## 0.1.29 source

- Added agent-attested chat approval for the exact Kepler-reviewed implementation
  plan as an alternative to terminal confirmation. Source revision `eb3f780`.
