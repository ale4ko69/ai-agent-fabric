# Metadata recovery review

Verdict: not ready to pass. Tests were not run.

The independent reviewer found these issues in the first implementation draft.

1. High severity. `task_specs.py` silently omits unreadable or path-rejected
   task sources. A preview could appear ready without exposing incomplete
   evidence. Report unavailable/unsafe sources and block apply when evidence
   cannot be inspected.
2. Medium severity. Git history discovery omitted tag refs and silently skipped
   per-ref errors or timeouts. Include tags and report incomplete scans. Apply
   must stay blocked when a scan could conceal conflicting metadata.
3. Medium severity. An I/O error after exclusive creation can leave a partial
   `task.json`. Make a failed write recoverable while preserving the refusal to
   replace a file that appears after preview.
4. Lower severity. The CLI can surface malformed `--owner-values` JSON or
   recovery errors as tracebacks. Return normal CLI diagnostics instead.

The reviewer confirmed that exact preview revalidation and the exclusive-open
race guard are present. The current review-context digest and artifact hashes
are in the durable specialist result.
