# Smells to avoid, and what each one actually looked like here

Every item happened in this repository, and is listed as the shape to recognise
rather than as advice — the generic version ("keep docs up to date") is what let
each of them through. Items marked *checked* are assertions in
`tests/test_repo_hygiene.py`, whose docstrings carry the incident; they stay
named here because spotting the shape is still the job.

`/smell` runs the `smell-auditor` agent over the tree and writes to
`SMELLS.local.md`, which is gitignored. Fix from that file; do not commit it.

## Documentation

- **A defence longer than the thing it defends.** The absence of a `make format`
  target was argued across five files and enforced by a hook, and **nobody had
  ever asked for it** — an agent's preference that hardened into project policy.
  Establish who set a rule before enforcing it. When the justification outgrows
  the decision, the decision is usually wrong, and length reads as doubt.
- **Describing the plan instead of the software.** The README opened with a
  step-numbered status checklist. The build order is the author's concern.
- **Narrating your own past wrongness.** "This used to be broken" belongs in the
  commit that fixed it; in a document it makes every other sentence provisional.
- **A number that has to be maintained by hand.** Test, file and line counts
  drift on the next commit. Derive it, or leave it out.
- **A document whose own contents are unfindable.** The README grew until the
  headline results sat behind three tables. Split by what a reader came for.

## Codebase

- **A test whose assertion is true for an unrelated reason.** Ask what a
  broken-but-different system would produce. Same answer → the test proves
  nothing. *Checked* for costs, which are 0.0 for any unpriced model.
- **A measurement that cannot detect its own misconfiguration.** An arm that
  observes refusals and records none looks identical to one never wired up.
  `rules/measurement.md`; the failure this repo is most prone to.
- **Reading an effect from the system's own counters** rather than from Redis,
  Postgres or the upstream's call count. Counters are a report.
- **A guard that blocks inspecting its own justification.** The `ruff format`
  hook also blocked `--check`, the only way to test the claim it rested on. A
  guard people cannot examine is one they switch off.
- **Comments that restate the mechanism.** The line already says what; the
  comment owes why, and what broke when it was otherwise.

## Orchestration and agent configuration

- **Configuration that does nothing** — a hook file no event references.
  *Checked, both directions.*
- **A measured constant baked into a definition**, in `rules/`, a command, an
  agent or a skill. Say how to derive it and which file holds it. *Checked for
  `rules/`.*
- **A results directory reused by a later campaign**, leaving published tables
  citing output no longer in the tree. *Checked.*
- **The same rule in two files.** It gets edited in one. Rules live in
  `rules/*.md`, `@`-imported once; `CLAUDE.md` points at them, and anything true
  of every repo stays in the account-wide file rather than being copied here.
- **A machine-local file reaching the remote.** `CLAUDE.local.md` did, from a
  branch cut before the ignore line existed. `.gitignore` protects only untracked
  files on branches carrying the rule; the pre-commit guard and
  `scripts/merge-pr.sh` are what actually hold.
- **Prose standing in for enforcement.** A rule that costs data if forgotten
  deserves a hook; a mechanically decidable one deserves a test; only a rule
  needing judgement belongs in a file that always loads.

## Design

- **A prohibition where a convention would do.** If git can undo it, it is not a
  guard's job.
- **A default that can serve an answer nobody asked for.** The semantic cache,
  semantic coalescing and shedding all can, and all three default off. A measured
  error rate is the operator's decision, not a flag to flip.
- **A capability claimed but not armed.** Shed-to-cheaper is built and refuses to
  arm on this hardware, and says so wherever it is mentioned. A claim whose limits
  a reader must discover is worse than an absent feature.
- **An abstraction with one caller**, and a config setting with no comment saying
  why its default is what it is — both asserted by `config.py`'s style.
