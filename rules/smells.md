# Smells to avoid, and what each one actually looked like here

Every item below happened in this repository. They are listed as the shape to
recognise, not as general advice, because the generic version ("keep docs up to
date") is what let each of them through.

`/smell` runs the `smell-auditor` agent over the tree and writes its findings to
`SMELLS.local.md`, which is gitignored. Fix from that file; do not commit it.

## Documentation

- **A defence longer than the thing it defends.** The absence of a `make format`
  target was explained in five places totalling a page of prose. Nobody had asked
  for the absence. When the justification outgrows the decision, the decision is
  usually wrong — and the reader reads the length as doubt.
- **Describing the plan instead of the software.** The README opened with a
  step-numbered status checklist. A reader wants what it does; the build order is
  the author's concern, not theirs.
- **Narrating your own past wrongness.** "This used to be broken and now is
  fixed" belongs in the commit that fixed it. In a document it makes every other
  sentence provisional.
- **A number that has to be maintained by hand.** Test counts, file counts and
  line counts drift the moment someone adds a test. Either derive it or accept
  that a stale one is worse than none.
- **A document long enough that its own contents are unfindable.** 959 lines of
  README meant the headline results sat behind three tables. Split by what a
  reader came for.

## Codebase

- **A test whose assertion is true for an unrelated reason.**
  `test_a_hit_records_zero_spend` asserted `usd_cost == 0.0` against a fixture
  with no rate-card entry, so it passed throughout the life of the defect it
  existed to catch. Ask what a broken-but-different system would produce.
- **A measurement that cannot detect its own misconfiguration.** An arm that
  observes refusals and records none looks identical to one that was never wired
  up. See `rules/measurement.md`; this is the failure this repo is most prone to.
- **Reading an effect from the system's own counters** rather than from Redis,
  Postgres or the upstream's call count. Counters are a report.
- **A guard that blocks inspecting its own justification.** The `ruff format`
  hook also blocked `--check`, the only way to check the claim it rested on. A
  guard people cannot examine is one they switch off.
- **Comments that restate the mechanism.** The line above already says what; the
  comment owes the reader why, and what broke when it was otherwise.

## Orchestration and agent configuration

- **Configuration that does nothing.** A hook file that is not registered in
  `.claude/settings.json` never runs. Anything declarative — hooks, agents,
  skills — needs one check that it actually fires.
- **The same rule in two files.** It will be edited in one. Rules live in
  `rules/*.md` and are `@`-imported once; `CLAUDE.md` points at them rather than
  restating them.
- **A machine-local file reaching the remote.** `CLAUDE.local.md` did, from a
  branch cut before the ignore line existed. `.gitignore` protects only files
  that are not already tracked and only on branches that carry the rule; the
  pre-commit guard is the part that actually holds.
- **Prose standing in for enforcement, or enforcement standing in for prose.** A
  rule that costs data if forgotten deserves a hook. Everything recoverable from
  git is a convention, and putting it in a hook is friction with no payoff.
- **A measured constant baked into a definition.** `campaign-auditor` carried a
  decision-log drop rate that a re-run had superseded; the number that replaced
  it was baked in the same way, in the same edit. A definition is checked in and
  read months later, and a figure inside one is a hand-maintained count with no
  owner and no test. Definitions state *how to derive* the number and *which file
  to read it from*. The same goes for `.claude/commands/` and any skill.
- **A results directory reused by a later campaign.** The single-flight run wrote
  into `loadtest/results/cache/` under new arm names, and git recorded the
  earlier campaign's files as deleted. Two published tables then pointed a reader
  at output that was no longer in the tree, and nobody noticed for a week. New
  campaign, new directory.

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
  why its default is what it is. Both are asserted here by `config.py`'s style,
  where every setting carries its reason.
