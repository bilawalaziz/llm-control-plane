# Delegation — what it looks like here

The rule itself is account-wide: every subagent run leaves a file in
`.claude/prompts/`, named `YYYY-MM-DD-<slug>.md`, holding the prompt verbatim,
what came back, and what it changed. This file is only what is specific to this
repository.

**The pre-commit hook refuses to stage `.claude/prompts/`**, not just
`.gitignore`, for the same reason `*.local.md` is guarded there: an ignore rule
protects nothing on a branch cut before it existed, and one of these has reached
a remote that way already.

**It has paid for itself once.** Three Explore agents planned the ops and admin
work here; two of the three findings they returned — `ops_page.py`'s relative
fetch and a superseded drop rate in `ops.py` — were defects nobody had gone
looking for. The prompts that surfaced them existed nowhere until this rule.

**Not a substitute for `NEXT.md`.** A defect a subagent finds is recorded there
like any other, one line, before it is fixed. The prompts file records how it was
found; `NEXT.md` records that it exists.
