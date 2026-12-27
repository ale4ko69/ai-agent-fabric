# Metadata recovery review

Verdict: PASS. Tests were not run during review.

The independent reviewer verified `__main__.py` directly, including the four
findings from the first review.

1. Package and document reads, malformed workflow evidence, and incomplete
   provenance are surfaced and block a ready preview
   (`task_specs.py:185–221, 235–285, 345–363`).
2. Git inventories heads, remotes, and tags. Repository, ref, history, and
   object-read failures are reported as incomplete
   (`task_specs.py:482–598`).
3. Failed exclusive writes close the descriptor and remove only the same
   device/inode created by that attempt (`task_specs.py:368–445`).
4. CLI errors are returned as argparse diagnostics, and malformed owner JSON is
   converted to a normal argument error (`__main__.py:853–865`).

The review also confirmed that `O_EXCL` protects a destination created after
preview, the preview digest is recomputed, only `task.json` is written, Git
commands use argument-list invocations with timeouts, and task memory remains
read-only. Regression tests assert that the memory database bytes and existing
chat claim remain unchanged.

Approved plan integrity was verified. `spec.md` is
`2169bbce0dfa6033ad1e4531c58c24aa53f78584000e5032980e228ca14e5929` and
`plan.md` is
`f1c2aae8f9c75dfb9d1f98cd75a6708a8000a48aac1c5256d92893ad21406b1c`.

The reviewer made no edits, ran no tests, and changed no Git state.
