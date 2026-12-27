# Final branch review

Verdict: PASS.

An independent read-only review checked the complete task branch against the
approved specification and plan. It confirmed the three approved scenarios,
the task-only scope, and the approved artifact hashes.

- Missing metadata recovery binds evidence, conflicts, unknowns, and owner values
  to an exact preview. Application creates only a missing `task.json`.
- Root routing uses a structured host request/result boundary. It requires exact
  project and client identity, complete paginated active and archived history,
  classification of project threads, and an acknowledged task receipt. The
  pinned Python runtime does not call Desktop APIs. The current supported path is
  through actual Codex host tools. Other clients without a verified adapter
  return `unsupported`.
- Same-client transfer checks project binding and exact preview integrity. A
  legacy null client requires matching source-client verification in the preview
  and durable transfer evidence. Existing dual-client protections remain.
- No unrelated project or local binding was changed.

The review found that Root history inventory needed active and archived
pagination. The project-entry instructions were updated to require both scans
through `nextCursor=null` before a host may report absence and create a Root.

Approved artifact digests remain unchanged:

- `spec.md` — `2169bbce0dfa6033ad1e4531c58c24aa53f78584000e5032980e228ca14e5929`
- `research.md` — `83620ad20c11e0d85f3aa81de2b8a274789059e54d0286ac8b0e51cf0a00a9ef`
- `plan.md` — `f1c2aae8f9c75dfb9d1f98cd75a6708a8000a48aac1c5256d92893ad21406b1c`

No tests were run by the reviewer. Targeted test results are recorded in
`session-state.md`.
