---
description: Merge a PR with the full before-and-after check sequence, in one command
argument-hint: "[pr-number]"
---

Merge a pull request through this repo's merge gate. **One command — do not run
the checks separately**, and do not skip to `gh pr merge`.

```bash
make merge PR=$1
```

Without a number it infers the PR from the current branch. To check without
merging anything:

```bash
make preflight PR=$1
```

What it does, and why each part is not optional, is in
[`scripts/merge-pr.sh`](../../scripts/merge-pr.sh) and the standing rule at
`~/.claude/rules/pr-merge.md`. In short: it refuses unless local matches the
remote head, the tree is clean, no machine-local file is tracked and links
resolve; it runs the gate on the branch; it merges with a **merge commit, never
a squash**; then it re-runs the gate on the updated base.

When reporting:

- **If preflight refuses**, say which check refused and paste its message.
  Nothing was merged — that is the script working, not a failure to work around.
- **If the post-merge gate fails**, say so immediately and prominently. The merge
  is already in and cannot be undone; the next step is to fix forward on the
  base, not to retry the merge.
- **Never** re-run with a check disabled to get a green result. If a check is
  wrong, fix the check in its own commit and say that is what you did.
- Report the merge SHA and confirm the branch was preserved. Branches are never
  deleted here.
