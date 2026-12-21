# Portable development workflow

This is the common workflow for a bound project. It is intentionally free of repository
paths, tracker identities, service ports, client-specific commands, and credentials.
Those belong to the project profile and optional adapters.

```text
User-level client bootstrap        Project-only pinned launcher
                 |                  |
                 +--> status, host/client detection, project context
                                      |
                              Root previews start or restores
                                      |
                  +-------------------+-------------------+
            Supported client handoff           Project-only explicit transfer
                  |                                       |
                  +--------> separate Socrates chat <-----+
                                      |
                                  task claim
                                      |
                       +--------------+--------------+
                   local correction  small bug    planned work
                     edit + evidence  tasks        Aristotle evidence
                                      + evidence       -> Plato plan
                                                       -> Kepler verdict
                                                       -> owner or delegated Root approval
                                                       -> Heracles implementation
                                                       -> Athena review
                                                       -> authorized validation
                                      |
                          local evidence and close-out
                                      |
                        rollout done or skipped with evidence
                                      |
                          completion and journal capture*
                                      |
                               recoverable archive
```

*Journal capture applies on releases that support the project journal.*

## Session start

1. Enter through the launcher for the chosen installation path. Use the user-level
   bootstrap for a user-level binding and the pinned local launcher from the
   verified root for project-only Fabric. See [the two setup paths](using-fabric.md).
2. Read project status and context. Resolve the detected host, available executables
   and selected client before choosing commands. An unbound project needs the
   owner's explicit instruction before setup.
3. Load the pinned release contracts and the project profile and overlay. Use
   `work` to route to a known task or intake for new work. On resume, inspect the
   saved package and pending results.

## Entry and restore discipline

Preview a new task with `start`. After the owner confirms the preview,
`start --apply` prepares the package and returns a `socrates_chat_request` for
a separate chat. With the Codex plugin, Root uses its supported client handoff.
With the project-only Codex adapter, follow the pinned project-entry skill and use
supported client capabilities, within owner authorization, to create a real Desktop
project chat or reopen the exact saved chat. Transfer the task id, pinned context, Socrates profile, task package and
activation packet. File installation and visible links establish only filesystem
state. Desktop skill discovery and claim/restore need evidence from the actual
client.

Only the separate chat can run `socrates claim`, using its real thread identity
from the client. If the identity or required handoff is unavailable, stop at the
entry or recovery boundary. `restore` reads the binding and pending state. Reopen
the exact bound chat to continue; preserve its claim and progress.

Socrates records checklist transitions with evidence for completed steps and a
reason and evidence for skipped steps. Discovery records findings, conflicts,
confidence and open questions before planning or implementation.

## Root observation and communication

Root is the owner's point of contact and follows every delegated task; do not
ask the owner to monitor Socrates chats. Root may observe and relay decisions
but may not claim, plan, delegate to specialists, implement, or write task memory.
Socrates visibly reports significant progress, questions, stops, exact decision
previews and completion in its own chat, with reason and next action. Root makes
decisions only within the owner's actual task-scoped authority and relays only
necessary owner actions. Do not request authorization already granted in the session.

For explicit task IDs, `observe <project> <task-id>... --json` provides independent
read-only durable snapshots and per-task errors. A missing or conflicting claimed
thread ID is not an observable chat. Root verifies identities and uses the selected
client's supported observation APIs when available. In a Codex client that exposes
`wait_threads` and `read_thread`, Root waits on verified chats in bounded intervals,
then reads each changed or timed-out chat and reconciles it with `observe`. On startup
or recovery, read all available pages up to a stated finite budget using returned
continuation cursors; report history incomplete if exhausted before the last page.
Deduplicate by thread and message/turn ID, but reconsider unresolved decisions even
if previously seen. Do not assume undocumented cursor persistence; after lost or
stale cursors start a new bounded scan. Use bounded backoff and a finite session;
state how observation will continue and explicitly report when it stops.

Keep distinct: active or inactive Root observation, client unavailable, incomplete
history, active chat, idle unfinished chat needing inspection, and terminal durable
state. An unchanged snapshot or elapsed time does not prove a hang. Client status and
memory are separate evidence; unsupported or unavailable client observation is unknown.
The CLI is a snapshot, not a background watcher and cannot wake or message a chat.
Root's decision, permitted transport, and Socrates acknowledgement are separate facts.
If there is no permitted way to wake an idle chat, Root reports the unresolved delivery
and next action; never claim receipt or success. Respect each client tool's own
permission rules, including requirements for direct user permission. No guarantee of
delivery exists while no supported observer is active.

## Triage and planning

- A local correction is a known isolated textual or styling fix; it retains changed-file
  evidence but needs no task package or plan.
- A small bug is reproducible, narrow, and already understood. It uses `tasks.md` and
  proportionate evidence without a spec or plan.
- A feature, a reproducible bug that is not already understood, or a feature rework is
  planned work. It requires a task package containing spec, research, plan, Kepler
  verdict, tasks, evidence, and session state.

For planned work, Aristotle establishes evidence, Plato creates the bounded plan, and
Kepler independently challenges it. Kepler cannot widen the spec: a new concern is
deferred or explicitly accepted by the human owner as a spec amendment, after which
Plato revises the plan and Kepler gives a fresh verdict.
The owner may approve the exact reviewed package or explicitly delegate that decision
to Root for the named task. The grant and Root's separate decision are agent assertions,
not authenticated proof; neither a general instruction to continue nor a grant alone
is approval. See [task specifications](task-specs.md#delegated-root-decision). The
separate New Product MVP contract remains owner-only.

## New Product (opt-in)

Choose New Product explicitly to explore an idea before ordinary planned work.
Codex Desktop supports entry through the user-level plugin or a bound project-only
Codex adapter. In both routes, the claimed Socrates chat records discovery and
presents an exact MVP contract for explicit owner approval before planning. The
reviewed implementation plan has its own approval. Follow the
[New Product guide](new-product.md) for both launch paths, handoff, discovery,
decision evidence, and restore.

## Execution and review

Heracles implements only the approved scope. After a state-changing action, the
orchestrator records fresh evidence before deciding the next action; it does not repeat
an assumed-successful command. Athena independently reviews changed work against the
acceptance criteria. Euclid performs validation only when the project has enabled its
validation capability. A checkpoint records evidence labels against the immutable gate
registry; it is not a substitute for the underlying evidence.

Any agent editing a file first inspects its current state and preserves the owner's and
other agents' changes. When the intended edit conflicts, stop on that file, report it
and agree on a resolution instead of overwriting or reverting those changes. This is a
practical operational rule, not an atomic guarantee against all concurrent processes.

## Interruption and close-out

Socrates submits and dispatches bounded requests. Specialists enqueue results by
idempotency key. Socrates acknowledges each result into durable project-local
memory and advances the workflow on the referenced evidence. On interruption,
inspect pending requests and results and acknowledge any completed handoffs. See
[delegation and artifact evidence](delegation.md).

Socrates records the task's changes and observed checks as close-out facts on
releases with journal capture. A completed task's journal entry survives
archival. `project journal` reads the local entries. `project release-notes`
writes versioned local notes from explicitly selected journal entries. Publishing
them is a separate action. See [project journal and release notes](cli.md#project-journal-and-release-notes).

An owner-authorized rollout may include committing task-scoped changes, pushing
to the configured remote and invoking the project's declared release action.
Record the actual outcome before completing a required rollout. When the owner
has declared autonomous delivery for the task, proceed through its authorized
steps on successful review and validation. A Guard outcome, missing delivery
mechanism, or scope or credential change requires an actionable status. When
rollout falls outside the accepted task, Socrates closes the durable `rollout`
step as `skipped` with an existing evidence artifact and a reason that records
the task's delivery boundary. Fabric captures the journal entry on releases with
journal support and marks the task complete only after every durable step is
`done` or `skipped`.

The claimed chat uses `socrates archive` with an auditable reason after
completion. The package moves from `active` to `archived`, keeping its history
available. A terminal Guard resumes only through `socrates resolve-guard` with
fresh project-local evidence and the owner's recorded direction.

## Report-driven delivery for one planned task

Use this baseline only when the reviewed plan calls for report-driven delivery and
the real, visible worker is already active. Socrates verifies the owner's explicit
decision against the exact preview, then uses the pinned release's `spec readiness
<project> <task> --json`. Require `ready: true` and `decision_source: human`; a
delegated Root decision or a checklist already at implementation is insufficient.
For a revision requiring approval retention, preserve and digest-check the private
historical bytes before a separately authorized canonical attestation. The phase
commands do not edit approvals. Obtain separate owner authority for the exact
repository, branch, delivery actor and applicable Git/GitHub operations.

At handoff Root runs `observe <project> <task> --follow --polls 12 --seconds 30 --json`.
The foreground command streams changed snapshots as JSON lines with bounded backoff,
deduplicates report IDs while reconsidering status/freshness, and visibly emits its
completion, exhaustion or unavailable event. Root reports relevant updates to the owner.
`delivery_observation` distinguishes unknown, stale and current reports; it does
not say the worker is alive, that any message reached Root, or that a CLI consumer
reported to the owner. If the observer cannot run, say so and leave receipt
unconfirmed. No journal polling, background watcher, tab wake or owner relay.

In the already-active, claimed Copilot Socrates turn, use
`socrates phase … coordinate --data <json>` and existing synchronous `task` and
shell tools. No native Python chat callback or wake transport is needed.

1. `{"action":"next"}` returns one `preflight` phase and report cursor, an
   unresolved `reconcile-only` attempt, or a stop. A persisted completion can
   close its existing lifecycle step here without redoing the effect.
2. For a preflight, prepare the evidence and otherwise-authorized request, then
   send `{"action":"start","preflight":<begin data>}`. `invoke-specialist`
   authorizes exactly one synchronous call to the returned role/request in this
   turn. Verify and acknowledge its result through the outbox. `invoke-local`
   authorizes only visibly reporting the final worker outcome. The driver owns
   freeze, sync, cleanup and any supported provider effects; do not run them separately.
3. For specialist or reporting evidence, send
   `{"action":"finish","outcome":<report data>}`. Continue with `next` after a
   verified phase result. `reconcile-only` allows inspection, never another
   dispatch. A task has one persisted budget of 24 driver calls or 120 seconds
   from its first admission; another process, turn or claim cannot reset it.
   Root can read the persisted stop and its reservation without continuing work.
   Stop visibly at a decision, unsupported capability or exhaustion. If the task/shell tool is unavailable,
   record or visibly explain the exact blocked action; never ask Root or the
   owner to relay routine worker results. No live behavior is inferred from
   source or a command response alone.

### Phase interface

Only the claimed Socrates chat uses the pinned command below. The low-level CLI
records and checks evidence (including read-only Git inspection). The
`coordinate` operation can perform the explicitly scoped provider/local Git
actions from the actual worker turn; it never invokes the client or a specialist:

```text
<launcher> socrates phase <project> <operation> --session <task> --client <client> --thread-id <actual-thread> --data <json> --json
```

For `enroll`, supply `{"revision": <current observed revision>}` before any dev
or review dispatch. Once enrolled, the existing `dispatch-request` requires
`--delivery-attempt`, proves it belongs to the request and claim, and checks
current human readiness and the lifecycle/Guard gates in the dispatch transaction.
Do not enroll based on a stale pointer or treat earlier dispatch as never sent.

Use `phase`, a distinct safe `report_id`, `revision` from `delivery_observation`,
`after` (the current report ID, or `null` initially), `facts` and `evidence`.
Evidence entries are `{"path":"<project-relative task evidence path>","sha256":"<digest>"}`.
The driver records machine-verified provider and Git outcomes with a digest and
attempt reference in the project ledger, without creating new worktree files.
For begin and completion include a `*-observation.json` artifact with the exact
`task_id`, `phase`, `revision`, `operation` (`begin` or `report`), `after` and
`facts`. Preserve the original and attach fresh corroborating local/provider
observations as separate artifacts; don't copy raw output containing secrets.
These are assertions by the claimed worker, not provider signatures, client
authentication, or proof of the owner's identity. The worker independently checks
every live fact against the selected host, repo, client and explicit authority.

The coordinator atomically stores a reservation and an in-progress report.
The existing specialist dispatch transaction consumes its reservation before
returning the one permitted in-turn handoff. For Git/provider effects, the
coordinator commits consumption first, then holds the effect fence through the
invocation. It rechecks the current claim, human readiness, binding/revision,
exact authority, report cursor, lifecycle, Guard and digested evidence. This
serializes cooperating Fabric writers, not unrelated changes to the repository.
If a response is lost or a
request might have been sent, do not run it again. Keep the intent on restart or
transfer; absence, elapsed time, and new claim are not evidence of non-submission.
Read-only reconciliation can adopt a positive outcome only when it can be tied to
the exact native request by the trusted provider. A copied Fabric attempt ID or a
matching PR found by resource search is not correlation. Otherwise remain unresolved; a Guard retry
decision never authorizes a resend. After a claim transfer, use the driver's
`next` preflight to reverify any completed push or PR against its original
reservation. Use the returned `after` cursor for the next unfinished phase
or a fresh review; do not replay the action, re-report the completed push or PR,
or assign it to the new claim. A mismatch blocks progression.

Use `report` with `status: completed` and `facts.observed_attempt` equal to the
reservation ID when evidence establishes the outcome. To report a stop use
`status: blocked` or `awaiting-decision`, a bounded `reason`, `next_action` and,
for a decision, `decision_actor` (`owner`, `root`, `socrates` or `repository-operator`).
Record concrete Guard failures through the existing Guard command and policy.
Silence or a turn ending is not an outcome.

For Git/GitHub authority, run `authority-preview` with `actions` and `target`;
it returns the exact project/task/revision/binding scope and `scope_sha256`.
Observe the actual owner decision for that preview. `authority-attest` takes the
same target/actions plus that digest and the actual `owner_chat_reference`.
This claimed-chat attestation is not independent authentication. It creates an
expiring decision event; a task JSON file or delegated Root decision is not a grant.
Record an observed revocation with `authority-revoke`, the exact `scope_sha256`
and `authority_sequence`, and the distinct owner revocation message reference.
The authorization event must still be current when the reservation is consumed.
`target` holds
`repository` (`owner/repo`), `remote`, task `branch` (not `main`) and
`delivery_actor` (the actual credential's verified account). Recheck the actual
decision and any scope change or revocation independently on resume and before
effects. Stop without dispatch on a missing capability, authority or current proof.

| Phase | Fresh preflight facts and action | Verify before `completed` |
| --- | --- | --- |
| `implementation` | `target`, exact `base`, `clean`, `from_synced_main`, queued dev `request_id`. Verify the one prepared branch starts at fast-forward-synchronized local main before handoff. | Exact `target` and `base`, acknowledged `result_id` with a digested JSON artifact `{"status":"implemented","base":"…","diff_sha256":"…"}`, and `scope_verified: true`. Fabric reads the actual task-branch diff. Stage authorized new candidate paths so they appear in that diff; unrelated untracked paths block. |
| `freeze` | Same `target`, original synchronized `base` and `diff_sha256`; stage only authorized outstanding changes. The driver checks the aggregate patch under separate local Git authority and does not add an empty commit. | Same fields plus current main `comparison`, unique `merge_base`, and real task-branch `head` regardless of commit count. Verify the complete binary-capable PR-style diff from `merge_base` to `head`. |
| `review` | Exact `target`, `base`, `comparison`, `merge_base`, `head`, `diff_sha256`, queued review `request_id` with frozen evidence as input. Athena independently reads the complete patch, not a per-commit sample. | Acknowledged `result_id` and Athena's digested JSON result `{"verdict":"pass","base":"…","comparison":"…","merge_base":"…","head":"…","diff_sha256":"…"}`. Close review and meet existing validation, close-out and rollout gates. |
| `publish` | Exact reviewed whole-branch facts and `target`; `safe_upstream` only for the same-name branch/remote. Push only the reviewed object, normally and without force. | Confirm remote `repository`, exact `head` and actual `upstream` (`remote/branch`). |
| `pr` | Same reviewed facts/target, `upstream`, verified `upstream_head`. Provider checks for conflicting open PRs before the ordinary create-by-branch call. | Independently read one open PR with exact `number`, `repository`, `head_repository`, `branch`, `base: main` and `head`. Record `provenance: created` or `pre-existing`; the latter cannot resolve a lost create response. |
| `merge` | Same reviewed facts/target, `pr` matching the recorded PR, `merge_mode: direct`, `gates_pass: true`, `queued: false`, `auto_merge: false`, and `match_head` equal to the reviewed tip. `merge_method` is `merge` by default, `squash` or `rebase` where allowed. Provider checks actual policy and uses direct REST merge with expected head `sha`. | Independently confirm merged PR, actual same-repo source and base `main`, actor, exact invocation integration commit, and method-appropriate ancestry/range on remote main. A queue entry or command response alone is not a merge. |
| `sync` | Same candidate/target and `integration_commit`; current `checkout` is main or the task branch, `clean` and `checkout_safe`. Compare `local_main` and verified fetched `remote_main`, require `fast_forward_possible: true`. After reserving, switch safely to main if needed. Never stash/reset someone else's work. | `clean`, `checkout: main`, correct `remote`, exact `previous_main` and `local_main` (the checked remote tip), `fast_forward_only` and `integration_in_main` for the actual integration commit. |
| `cleanup` | Same candidate/target and integration, clean main, `integration_in_main`, `safe_branch_delete` and matching `branch_head`. Check ownership, worktrees and whether ordinary safe deletion accepts the branch. | Clean main with unchanged `local_main`, matching `remote` and `integration_commit`, `integration_in_main` and `branch_absent`. Don't force-delete to work around a squash/rebase refusal. |
| `root-report` | Same candidate and target, exact `pr` facts, `integration_commit`, `local_main`, `clean` and `branch_absent`. | Same facts with `worker_visible: true`. Root must actually read the current report and report to the owner; a worker's final report cannot record `root_receipt`. |

Tip drift invalidates the review even if the patch digest is unchanged. On a
`fresh_review` preflight, prepare a distinct Athena request with both the frozen
evidence and the new review observation as inputs, and include `fresh_review: true`.
Fabric independently checks current remote `main` at review reservation, dispatch,
completion, and post-review drift detection. The owner must explicitly include
`read-remote-main` in the exact authority preview and attest that scope; prior
grants do not imply it. Dispatch and completion require the same current
decision used to reserve the review. The same grant must accompany each remote
write action at preparation and through its send fence, even for a direct
`start`. Merge confirmation requires current read authority; it never grants a
second send. Root observation does not use credentials.
A stale local comparison is insufficient. If the authenticated main commit is
missing locally, the driver fetches only that exact object ID and its required
history from the verified GitHub repository with the same credential. It checks
that the exact commit is now available and rereads authenticated main before
using it. This does not update local main, tracking refs, or `FETCH_HEAD`.
Use the returned `comparison` to calculate the unique merge base against the
current task-branch tip; do not run a separate fetch or move local main for review.
If retrieval, readback, or the merge base cannot be verified, stop. A fresh review
neither rewinds the checklist nor releases or replays a remote reservation.

The GitHub provider requires an explicitly supplied `GH_TOKEN` for the authorized
account. Never put it in CLI JSON, artifacts or chat. It verifies `/user` with that
token and uses the same token as the HTTPS Authorization header for Git. Push uses
a temporary bare Git repo with isolated home and config, only the local object
store as an alternate, and no helpers, redirects, force, tag following, mirror or
submodule push. A project pre-push hook blocks this transport rather than being skipped.
The exact same-name remote branch must already exist at the last read immediately
before push. This is a preflight, not an atomic guarantee against a racing deletion.
For the combined managed-chat and release change, inspect the exact reviewed diff
and the paths and contents of every commit the exact push can publish, including
files added and later removed. Keep private approvals, evidence and discarded
drafts out of both; stop before push and report privately if exclusion or coverage
cannot be established. This is a privacy check, not per-commit product review or
authority to rewrite history.

PR create and merge have immediate but **non-atomic** preflights. PR creation uses
the source branch; the merge precondition binds the head, not the base. A readback
mismatch does not undo an effect. Reconciliation reads the exact PR returned by the
invocation before checking branch drift. Direct merge inspects effective `main`
rules and bypass grants that could apply to the credential. A refused, timed-out
or incomplete policy read is not absence. If GitHub denies access to an
applicable ruleset or omits its bypass actors, direct merge is `unsupported`
with the scoped credential; do not switch to privileged credentials. Transport
failure, timeout, and rate limiting are reported separately. An existing
reservation stays `reconcile-only` even when its capability is unsupported.
Unresolved bypass, an unclean mergeability state, or a queue requirement also
stops direct merge. The provider changes neither protections nor settings.

Read-only reconciliation remains possible for an exact previously captured
invocation receipt. A matching object without that receipt cannot resolve a
possibly-sent request. Git sync and ordinary safe deletion require a verified
merge and actual clean Git state. Root receipt remains distinct.

## Guards and concrete failures

When a declared Gate or concrete command fails, Socrates first writes an evidence
artifact, then records it through `guards failure`. Guards return a deterministic
`retry`, `block`, or `escalate` outcome and never rerun work themselves. A
`retry-then-escalate` policy retries only the first two failures for the same
session/taxonomy/Guard, then escalates the third. A Harness behaviour signal is not a
Guard failure and does not invoke a Guard. See [Guards](guards.md).

## Harness retrospective

When a user corrects agent behaviour, a required instruction is missed, or a repeated
failure appears, Socrates records a minimal project-local Harness signal without copying
the conversation. On demand, Harness reads all signals since its last approved run, and
Socrates creates an evidence-backed retrospective report. Kepler reviews each proposal
for proof and scope; the human accepts, rejects, or defers it. The Harness cursor
advances only after that approval using the input's immutable signal-log watermark. It does not use calendar gaps, so a project may be
inactive between runs without losing the correct analysis window. Client hooks may help
capture or restore this state, but only through the selected adapter. See
[Harness](harness.md).

## Optional integrations

Tracker, repository-host, notification, documentation, and UI/UX actions are not
workflow prerequisites. A project enables each through a declared capability and
configuration. No remote update happens solely because a task was opened or resumed.

## Evidence, continuity and economy

Each role distinguishes observations, inferences and hypotheses, references relevant evidence and identifies unknowns. Give research and checks a concrete purpose and expected coverage. Reuse current evidence and accepted decisions; repeat completed work only for a specific new reason such as changed inputs or a confirmed failure. Retain required gates and address confirmed defects.

By default, validate the changed function or feature and the behavior directly affected. For text-only changes, inspect the text and its delivery rather than running the whole installer. Run the full suite only for confirmed broad impact or a mandatory project gate, once at the end unless the gate requires another timing. Repeat checks only for a specific new reason. Report unrelated failures and track them separately. Preserve required security checks.

For a proof of concept, scale checks to the experiment's objective and actual environment. A full security audit and a search for every hypothetical threat are not required by default; mandatory checks still apply. Record confirmed serious risks, including evidence and consequences, in a separate document for the specific feature. Decide separately what to address now or later without automatically expanding or redesigning the task. Do not conceal an immediate risk or claim readiness for real use while a material risk remains unresolved. Protect real data and live infrastructure. Before real use or publication, perform the security checks required for the actual environment and intended use.

Root follows actual task state and resumes authorized work where supported, gives concise progress and next actions, and does not request confirmation again for decisions already made within scope. Distinguish installation, discovery, execution and observed behavior; report unavailable capabilities as unknown. Before and after a large task, identify the current client and inspect its usage counter if exposed; report unknown when unavailable. These rules apply to supported local and cloud clients, including Codex and Copilot, without assuming a particular adapter or counter exists or promising automatic monitoring.

Report briefly and coherently what was done, any concrete problem, and the next step. Explain necessary technical terms in plain language and avoid invented or unclear labels.

Honor applicable project task and branch rules in plans and handoffs. Where one task branch is required, finish its PR, merge, main synchronization, change accounting and cleanup before the next task branch. Where separate commits are required for completed subtasks, keep those commits on the task branch; the PR covers the whole task. An additional worktree requires direct owner instruction and an independent task that does not touch the main task files when those project rules apply.
