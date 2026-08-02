# Smells to avoid, and what each one actually looked like here

Every item below happened in this repository. They are listed as the shape to
recognise, not as general advice, because the generic version ("keep docs up to
date") is what let each of them through.

`/smell` runs the `smell-auditor` agent over the tree and writes its findings to
`SMELLS.local.md`, which is gitignored. Fix from that file; do not commit it.

**Four of these are now assertions rather than entries** — `tests/test_repo_hygiene.py`
holds configuration that does nothing, a measured constant with no source, a
results directory reused by a later campaign, and a cost that is zero for an
unrelated reason. Each docstring there carries the incident. They stay named
below in one line each, because recognising the shape is still the job; what
moved is the story.

## Documentation

- **A defence longer than the thing it defends.** The absence of a `make format`
  target was explained in five places totalling a page of prose, enforced by a
  hook, and **nobody had ever asked for it** — it was an agent's preference that
  hardened into project policy and got re-argued every session. Before enforcing
  an inherited rule, establish who set it: the user, the code's behaviour, or a
  previous session. When the justification outgrows the decision, the decision is
  usually wrong, and the reader reads the length as doubt.
- **Describing the plan instead of the software.** The README opened with a
  step-numbered status checklist. A reader wants what it does; the build order is
  the author's concern, not theirs.
- **Narrating your own past wrongness.** "This used to be broken and now is
  fixed" belongs in the commit that fixed it. In a document it makes every other
  sentence provisional.
- **A number that has to be maintained by hand.** Test counts, file counts and
  line counts drift the moment someone adds a test. Derive it, or accept that a
  stale one is worse than none.
- **A document long enough that its own contents are unfindable.** The README
  grew until the headline results sat behind three tables. Split by what a reader
  came for.

## Codebase

- **A test whose assertion is true for an unrelated reason.** Ask what a
  broken-but-different system would produce; if the answer is the same, the test
  proves nothing. *Checked.*
- **A measurement that cannot detect its own misconfiguration.** An arm that
  observes refusals and records none looks identical to one that was never wired
  up. See `rules/measurement.md`; this is the failure this repo is most prone to.
- **Reading an effect from the system's own counters** rather than from Redis,
  Postgres or the upstream's call count. Counters are a report.
- **A guard that blocks inspecting its own justification.** The `ruff format`
  hook also blocked `--check`, the only way to test the claim it rested on. A
  guard people cannot examine is one they switch off.
- **Comments that restate the mechanism.** The line above already says what; the
  comment owes the reader why, and what broke when it was otherwise.

## Orchestration and agent configuration

- **Configuration that does nothing.** A hook file not registered in
  `.claude/settings.json` never runs. *Checked, both directions.*
- **A measured constant baked into a definition**, in `rules/`, `.claude/commands/`,
  an agent or a skill. State how to derive it and which file holds it. *Checked
  for `rules/`.*
- **A results directory reused by a later campaign**, leaving published tables
  citing output no longer in the tree. *Checked.*
- **The same rule in two files.** It will be edited in one. Rules live in
  `rules/*.md`, `@`-imported once; `CLAUDE.md` points at them rather than
  restating them, and anything true of every repo on this machine stays in the
  account-wide file and is not copied down here.
- **A machine-local file reaching the remote.** `CLAUDE.local.md` did, from a
  branch cut before the ignore line existed. `.gitignore` protects only files not
  already tracked, and only on branches carrying the rule; the pre-commit guard
  and `scripts/merge-pr.sh` are the parts that hold.
- **Prose standing in for enforcement, or enforcement standing in for prose.** A
  rule that costs data if forgotten deserves a hook; one that is mechanically
  decidable deserves a test. Everything recoverable from git is a convention, and
  putting it in a guard is friction with no payoff. A rule that needs judgement
  stays here — and is the only kind that should.

## Design

- **A prohibition where a convention would do.** Ask what the failure costs. If
  git can undo it, it is not a guard's job.
- **A default that can serve an answer nobody asked for.** The semantic cache,
  semantic coalescing and shedding all can, and all three default off. A feature
  with a measured error rate is a decision for the operator, not a flag to flip.
- **A capability claimed but not armed.** Shed-to-cheaper is built and refuses to
  arm on this hardware. That is stated wherever it is mentioned; a claim whose
  limits a reader has to discover is worse than an absent feature.
- **An abstraction with one caller**, and a config setting with no comment saying
  why its default is what it is. Both are asserted by `config.py`'s style, where
  every setting carries its reason.
