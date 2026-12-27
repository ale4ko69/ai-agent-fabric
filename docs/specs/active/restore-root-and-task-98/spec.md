# Restore task metadata and establish the project Root

## User Value

Projects can recover a task whose metadata file is missing without losing or
inventing task history. Incoming work reaches one verified project Root chat,
which can be reused or created through an actually supported client capability.
An explicitly authorized transfer can move a task to a fresh chat of the same
bound client while preserving its lifecycle, approvals, and audit trail.

## Scope

- Reconstruct a missing `task.json` from existing task documents, project-local
  memory, Git history, and reliable archives. A preview identifies each field's
  evidence, provenance, conflicts, and unknowns. Apply only a complete, reviewed
  reconstruction while the file is still absent. Do not create a new task claim
  or rewrite any source evidence.
- Resolve a project's Root chat by verified project and client identity. Reuse
  an exact recorded Root when it can be confirmed on the client's identity
  surface. When no verified Root exists, request or perform creation only through
  a supported client capability, record its actual identity, deliver the task,
  and confirm receipt before reporting success. Describe unsupported client
  capabilities as unsupported.
- Support an explicit transfer to a fresh, verified chat in a single-client
  project, including a legacy claim whose client is unset and a claim whose
  saved client is the same client as the destination. Retain the existing
  dual-client transfer behavior and all approval, quiescence, verification,
  replay, stale-preview, lifecycle, and history protections.

All three scenarios are the planned-work baseline for this task. State remains
project-local. Client chat identifiers and local bindings are not added to
tracked task artifacts.

## Non-Goals

- Recovering or overwriting a present but invalid `task.json`.
- Guessing task fields, chat identities, client support, or successful delivery.
- Creating a fresh claim when restoring task metadata, archiving a task because
  it appears stale, or editing task memory by hand.
- Enabling another client, changing any project's binding, or modifying another
  project.
- Replacing the real client chat with a native subagent, a persona file, or an
  unverified chat title.
- Running the full test suite or running any tests before the explicitly
  authorized validation phase.

## Acceptance Criteria

1. Missing task metadata has a read-only preview that exposes proposed values,
   evidence paths and kinds, conflicts, and unknowns. Apply is explicit and
   fails if evidence changed, the destination file appeared, required values
   remain unknown, or sources conflict. Owner-supplied values may resolve only
   fields without conflicting evidence and are recorded as owner-supplied.
   Conflicts remain blocked until supported by additional evidence. Applying
   changes only the missing metadata file and leaves memory, task documents,
   approvals, and chat claims unchanged.
2. Root routing returns a verified existing Root only when project, client, and
   exact chat identity are corroborated. Otherwise it uses a supported real-chat
   creation and delivery capability or returns an actionable unsupported or
   ambiguous result. No duplicate Root is created while identity is unknown.
   The task is not reported delivered until the destination acknowledges it.
3. Explicit same-client transfer works for an unset legacy client and for an
   existing same-client claim in a single-client binding. It rejects an
   unbound client, identical or previously used destination, missing approval,
   stale preview, non-quiescent source, unverified source client, or unverified
   destination. For a legacy claim, the source-client verification is explicit
   and included in the reviewed transfer preview. Successful transfer preserves
   task progress, approvals, attribution, and transfer history, and fences the
   former chat.
4. Existing dual-client transfer remains supported with its current safety
   gates. No transfer changes the binding or enables a client.
5. Focused regressions cover all three scenarios and their negative cases. An
   independent review checks the complete task branch. The full suite and all
   other tests remain unrun until an explicit validation phase.

## Constraints

- Build on the merged #96 work and current `main`, with one task branch and
  separate commits for the three implementation slices.
- Preserve evidence and existing task history. Do not change unrelated task
  packages or local project bindings.
- Use a supported client identity surface for Root discovery, creation, and
  receipt. Keep client-specific behavior at the host boundary, not in generic
  Fabric assumptions.
- Root has task-scoped authority to approve the reviewed plan. That decision is
  separate from approval of delivery or other rollout actions.

## Open Questions

- Which current host capability can enumerate and create real Root chats for
  each supported client, and what exact readback establishes receipt? The
  current host exposes project chat listing, creation, and thread reads for the
  selected client. No equivalent operation is exposed for the other bound
  client in this session.
- Which sources are authoritative enough to recover each required metadata
  field, and which conflicts must stop application?
