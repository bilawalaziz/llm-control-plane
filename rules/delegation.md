# Delegation — write down what you asked, and what came back

**Every subagent run leaves a file in `.claude/prompts/`.** Exploration, planning,
review, a decision handed to another model — all of it. One file per delegation,
named `YYYY-MM-DD-<slug>.md`, written **when the agents are dispatched** rather
than after they return.

Each file holds three things:

- **the prompt, verbatim** — what was actually sent, not a summary of the intent;
- **what came back** — the findings, including the ones that turned out to be
  wrong or already fixed;
- **what it changed** — the plan that resulted, or the decision it settled.

The directory is gitignored and the pre-commit hook refuses to stage it, for the
same reason `*.local.md` is treated that way: it records how this working copy was
worked on, not what the project is.

## Why

**A delegated search is the one kind of work with no artefact.** Editing a file
leaves a diff; running a campaign leaves a results directory; asking an agent to
sweep the tree leaves a paragraph in a context window that is gone at the end of
the session. The next session re-dispatches the same agent against the same tree
and pays for the same answer.

**The prompt is the part worth keeping, more than the answer.** An agent that
returned nothing useful usually did so because of how it was asked, and that is
only visible if the asking was written down. Three Explore agents planned the ops
and admin work in this repo; two of the three findings they returned —
`ops_page.py`'s relative fetch and a superseded drop rate in `ops.py` — were
defects nobody had gone looking for. The prompts that surfaced them existed
nowhere until this rule.

**A finding that lives only in a session's context is lost when the session
ends.** That is already the rule for defects, which go to `NEXT.md`. This is the
same rule for the search that produced them.

## What this is not

Not a transcript. The subagent's full JSONL output is large, mostly tool noise,
and reading it back into a context window is the failure this file prevents.
Write the prompt and the conclusion; leave the tool calls where they are.

Not a substitute for `NEXT.md`. A defect found by a subagent is recorded there
like any other, as a one-line checklist entry, before it is fixed. The prompts
file records how it was found; `NEXT.md` records that it exists.
