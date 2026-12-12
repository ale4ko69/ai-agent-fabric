# Guards and concrete failures

Guards process concrete, evidenced execution failures. They are not the Harness
retrospective and they do not store conversation text.

## Ownership and flow

```text
specialist returns typed result or command evidence
  -> Socrates writes a project-local evidence artifact
  -> Socrates invokes `guards failure`
  -> durable failure + deterministic Guard outcome are written to memory.db
  -> identifier-only Guard audit is appended to harness/trace.jsonl
  -> Socrates obeys retry, block, or escalation outcome
```

Specialists never call the Guards writer and never write `memory.db`, Harness signals,
failure records, or outcomes. They return artifacts and typed results to Socrates. The
Socrates lifecycle is started by `start task` and resumed by `restore task`; it is the
only actor allowed to invoke the Guards command.

## Durable record

Every failure needs these fields:

- `session`: the task-local Socrates session;
- `idempotency-key`: one stable key for this observed failure;
- `incident-id`: a stable key shared only by retries of the same incident;
- `guard`: a release-declared immutable policy boundary (which supplies its taxonomy
  and policy); and
- `artifact`: an existing, project-relative evidence artifact.

The database stores the failure and its outcome separately in `guard_failures` and
`guard_outcomes`. Replaying the same idempotency key returns the original outcome; it
does not create another failure or consume another retry. Task restoration includes
both lists, so Socrates sees unresolved blocked or escalated work before choosing the
next action.

```bash
ai-agent-fabric guards failure /path/to/project \
  --session <task-id> \
  --idempotency-key <stable-observation-id> \
  --incident-id <stable-incident-id> \
  --guard command \
  --artifact docs/specs/active/<task-id>/evidence/test-failure.md --json
```

`block` returns `block` immediately. `retry-then-escalate` returns `retry` for the
first and second recorded failures for the same session/taxonomy/guard; the third
returns `escalate`. Guards do not silently rerun a command: Socrates must create a new
bounded attempt, preserve its evidence, and record a new failure only if that attempt
also fails.

The retry counter is additionally scoped to `incident-id`. While an incident is in its
`retry` state, that id is locked for the task and Guard: a caller cannot reset the
counter by submitting a different id. A new incident begins at attempt one only after
the older incident has reached a terminal `block` or `escalate` outcome.

The guard identifier is resolved against immutable `core/guards.json` from the release
pinned by the project. The recorder cannot supply its own taxonomy or retry policy.
When `harness checkpoint` fails, it automatically records the pinned `checkpoint`
Guard using its required session, failure id, and pre-written evidence artifact.

## Recording a successful retry

Once the retry actually succeeds, the claimed Socrates chat records fresh local
success evidence and the exact latest failure and incident identity:

```bash
ai-agent-fabric socrates guard-retry-success /path/to/project \
  --session <task-id> --thread-id <claimed-thread-id> \
  --idempotency-key <success-id> --guard command --incident-id <incident-id> \
  --failure-key <latest-failure-id> \
  --artifact docs/specs/active/<task-id>/evidence/retry-success.md --json
```

A transaction records the evidence path and SHA-256 as a durable completion
record and removes only that retrying incident lock. It preserves failures and
outcomes. Repeating the exact request is harmless, even after a newer incident
starts; changing any field or evidence bytes under the same key is rejected.
Completed and terminal incident identifiers cannot be reused. Historical retrying
locks require an individually evidenced successful retry and their latest failure;
terminal, ambiguous, and mismatched incidents are rejected. This records an
attestation, not independent proof that a command succeeded.

Memory schema 15 migrates the active incident table transactionally and retains a
compatibility view under its old name. Existing pinned readers and writers require
the old name to be a table and therefore fail closed; the old initializer cannot
create its required index on that view. They cannot safely operate on upgraded
memory. A version-aware updater also rejects a newer database. Preserve a verified
offline backup before adoption: no in-place rollback to an older writer is supported
after migration, and restoring an older backup would discard all subsequent work.
A source checkout or fixture is not proof that a running pinned project was recovered.
Stop the project and use its separately authorized preview and offline update before
invoking the new command. The compatibility barrier is not protection from a process
that directly alters SQLite schema or replaces the database.

## Owner-authorized recovery

After the documented cause of a `block` or `escalate` outcome is addressed, the
claimed Socrates chat records the owner direction and fresh project-local evidence:

```bash
ai-agent-fabric socrates resolve-guard /path/to/project \
  --session <task-id> --failure-key <failure-key> \
  --artifact docs/specs/active/<task-id>/evidence/guard-resolved.md \
  --owner-direction <safe-summary> --json
```

This creates an immutable resolution record; it does not edit the original Guard
failure or outcome. The lifecycle then resumes its already-preserved current step.

## Interrupted trace delivery

The database transaction writes both the failure/outcome and an identifier-only pending
trace event. The event is then delivered to `harness/trace.jsonl` using its failure key
as an idempotency key. If the process stops between those operations, root `restore`
remains read-only; a subsequent Socrates claim flushes pending events idempotently.

## Different from Harness signals

```text
concrete failure + evidence artifact -> Guards -> retry/block/escalate
user correction or behaviour concern -> Harness signal -> retrospective investigation
```

`socrates signal` stores only category, optional task id, and artifact reference in
`harness/signals.jsonl`. It never creates a Guard failure, never changes a Guard
outcome, and never retries, blocks, or escalates work. A later retrospective requires
evidence, Kepler review, and human approval before it can propose an improvement.
