# Delegation — what it looks like here

Every subagent run leaves a file in `.claude/prompts/`, named
`YYYY-MM-DD-<slug>.md`, holding the prompt verbatim, what came back, and what it
changed.

**The pre-commit hook refuses to stage `.claude/prompts/`**, not just
`.gitignore`, for the same reason `*.local.md` is guarded there: an ignore rule
protects nothing on a branch cut before it existed, and one of these has reached
a remote that way already.

**Not a substitute for `NEXT.md`.** A defect a subagent finds is recorded there
like any other, one line, before it is fixed. The prompts file records how it was
found; `NEXT.md` records that it exists.
