# Client-host protocol for coordinated updates

This protocol is for an agent running in a client host that exposes supported tools.
It does not add a standalone CLI connection to that host. An observation, report or
empty process list is not an offline lease and is never accepted as authority to set
`--offline-confirmed`. Unknown consumers remain a blocker. Do not edit a scheduler's
storage, invent an endpoint or move a chat to interrupt it.

## Bounded host procedure

For a Codex Desktop host, the available primitives may include `list_threads`
(`mode: "history"`, following returned cursors), `wait_threads` for known thread
identifiers, and `automation_update` (`mode: "view"`, with an actual automation ID).
An automation update uses only the update variant and fields actually exposed by
that host's current tool schema. These tools are host capabilities, not Python APIs;
their availability and coverage must be checked in the running host. The absence of
a complete scheduler inventory or a stop-and-prevent-restart operation is a blocker,
not permission to substitute another API.

1. Verify the requested project roots, their linked worktrees and client bindings.
   Inventory known project chats using the host's supported thread-listing tool,
   including all available pages; associate a chat only where its actual project and
   working directory establish the mapping. A missing page, ambiguous working tree,
   unavailable host or unknown external consumer is a coverage gap. Waiting for a
   known active chat to finish is observation, not a guarantee against restart.
2. Identify candidate scheduled automations using the host's documented inventory and
   view each exact identifier with its supported view tool. A project identifier alone
   does not prove that a job does not touch other projects or worktrees. Inspect the
   full original definition and status and verify the requested scope and effects.
   Retain enough non-secret evidence, including a digest of the full definition, to
   compare it with the later state without recording secrets.
   Ambiguous mapping, unenumerated schedulers and an unavailable or incomplete view
   are blockers. Never claim that a paused schedule proves a currently running job
   has stopped.
3. If the owner has authorized pausing a particular, fully mapped automation, use the
   host's supported update tool and its actual current schema to pause that item,
   preserving every other field. Re-read and compare its definition and status. Record
   the tool result and the exact state observed after the change. If the tool cannot
   expose the necessary arguments or status, stop; do not emulate it by editing files.
   Observe known running instances through supported tools where available and wait
   for them to finish. Pausing does not prevent an independent actor from restarting
   an item, and the tool has no established compare-and-swap guarantee.
4. Determine whether every consumer of each target and every affected shared Git
   worktree is stopped and cannot restart for the whole operation and recovery. The
   above Desktop observations alone do not establish that condition: arbitrary
   clients, external schedulers and new chat launches may be unobservable or
   uncontrollable. If the condition is not genuinely established, report the exact
   gap, do not assert `--offline-confirmed`, and do not apply. A human's or agent's
   approval of a plan is not evidence of an offline window.
5. Only under a genuinely maintained window, invoke the trusted source runner's
   `project update-many` in one supported persistent terminal. Present the exact
   displayed preview, its digest, consumer coverage and shared-worktree effects to the
   owner or an explicitly authorized reviewer. After a distinct explicit decision for
   that preview, the agent may supply the terminal response to that same process.
   The response is an agent assertion, not authenticated reviewer identity or a
   claim that a person typed at the terminal. Re-present changed previews and obtain
   a new decision. If the host cannot deliver or observe the decision, stop.
6. Keep the window until the command and any recovery complete. Follow the command's
   result and recovery preview; do not infer success from a started process. Restore
   only automation statuses that this operation actually changed, after reading the
   current full definition and comparing it with the recorded paused state. Preserve
   prior paused items. If any field or status changed, ownership is uncertain or a
   tool result was lost, leave the item untouched and report the conflict. This
   check cannot eliminate a race with an external editor; never call it atomic.

## Bounded observation record

The host may retain a project-local report containing the target and worktree
identities, the source and preview digests, known chat and automation identifiers,
the tool observations and times, original and changed automation states, explicit
decision reference, blockers, restoration results and next action. Each observation
is marked `observed`, `changed`, `unknown` or `conflict`; `unknown` is not equivalent
to `stopped`. The report excludes secrets and full client conversations. It is evidence
for a reviewer, not an authenticated identity, an exhaustive inventory, a maintenance
lease or an input that grants the CLI permission to apply.

The portable transcript shape is:

| Field | Type and meaning |
| --- | --- |
| `schema_version` | Integer `1`. |
| `targets` | Array of objects with canonical `project` and `worktrees` (array of canonical paths). |
| `source_sha256`, `preview_sha256` | Lowercase SHA-256 strings, or `null` before a preview exists. |
| `observations` | Array of objects: `kind` (`chat`, `automation`, `process`, `other`), `id` (actual host identifier or `null`), `state` (`observed`, `changed`, `unknown`, `conflict`), `detail` (bounded non-secret string), and `observed_at` (UTC timestamp). |
| `changes` | Array of objects containing an actual automation `id`, original and observed changed definition digests, non-secret fields required for restoration, and restoration `state` (`pending`, `restored`, `conflict`, `unknown`). If safe restoration needs a secret or inaccessible field, stop and report the conflict. |
| `decision_reference` | Actual source chat reference for the explicit preview decision, or `null`; an agent assertion only. |
| `blockers` | Array of bounded non-secret strings; empty does not itself prove coverage. |
| `next_action` | Bounded non-secret string describing the next operation or inspection. |

Do not convert this record to an offline confirmation or pass it as an approval
token. Unknown coverage and unconfirmed control still block actual application.
