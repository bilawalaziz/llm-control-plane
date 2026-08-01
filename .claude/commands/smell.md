---
description: Sweep the repo for smells and write findings to the gitignored SMELLS.local.md
---

Run the `smell-auditor` agent over this repository.

It checks the tree against `rules/smells.md` — documentation that defends itself,
tests that pass for unrelated reasons, agent configuration that never fires,
guards where a convention would do — and writes `SMELLS.local.md` at the repo
root.

That file is gitignored and the pre-commit hook refuses to stage it. It is a
working document: read it, fix what is worth fixing, and let the next sweep
overwrite it.

Do not fix anything in the same pass as the audit. When you report back, give the
verdict and the findings that would read worst to a stranger — not the whole
file, which the user can open.
