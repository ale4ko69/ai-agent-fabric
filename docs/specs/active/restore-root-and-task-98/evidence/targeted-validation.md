# Targeted validation

Validation ran after independent review and used the repository's `unittest`
cases directly with `PYTHONPATH=src`. The Python environment does not have
`pytest` installed. No full suite was run.

## Metadata recovery

Nine focused tests passed:

- provenance-bound preview and missing-manifest application
- conflict and stale-preview rejection
- unreadable-source and missing-source reporting
- partial-write cleanup
- tag-only Git evidence
- Git history timeout reporting
- memory and chat-claim preservation
- malformed owner JSON diagnostics
- missing-package CLI diagnostics

## Root routing

Three focused tests passed:

- schema migration from version 18 is idempotent
- exact identity and acknowledged receipt are required, including reuse
- ambiguity, incomplete history, invalid task identity, and unsupported clients
  do not persist a Root identity

## Same-client transfer

Three focused tests passed:

- existing dual-client transfer preserves task progress and fences the old chat
- same-client and preview-bound legacy source verification work in a single-
  client binding, while an unbound destination is rejected
- report-driven delivery continues under the verified transferred claim

The first transfer run exposed memory-schema export compatibility and claim-record
validation issues. Fixes were reviewed before the final passing run.
