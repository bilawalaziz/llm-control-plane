---
description: Sweep the repo for smells, then plan the repairs — two agents, two files, on purpose
---

Detection and repair are separate steps here. A finding fixed in the same pass as
it is found is a finding nobody reviewed, so each half is a different agent
writing a different file.

## 1. Detect

Run the `smell-auditor` agent over this repository. It checks the tree against
`rules/smells.md` — documentation that defends itself, tests that pass for
unrelated reasons, agent configuration that never fires, guards where a
convention would do — runs a mechanical pass first (wider ruff selection, link
resolution, hand-maintained counts, claims traced to code), and writes
`SMELLS.local.md`.

Read that file before going further. Each finding records **how it was found**,
so a mechanical hit and a judgement call can be told apart.

## 2. Plan

Run the `remediation-planner` agent. It re-verifies every finding against the
current tree, drops the ones that no longer hold, and writes `FIXPLAN.local.md`:
exact file, exact change, why it is right, how to verify it, grouped into commits
that each stay green.

## 3. Apply

Yours to decide, from the plan. Findings that need a decision rather than an edit
are listed separately and are the ones worth your attention first.

Both files are gitignored and the pre-commit hook refuses to stage them. They are
working documents — let the next sweep overwrite them.

When you report back, give the verdict and the findings that would read worst to
a stranger, not the whole file, which the user can open.
