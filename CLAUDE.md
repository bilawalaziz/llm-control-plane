# CLAUDE.md

Guidance for Claude Code (and any agent) working in this repository.

**Rules live in two places.** Anything that holds across every repo on this
machine — commit discipline, PR flow, never-destroy, the GPU budget, recording a
finding before fixing it — is in the account-wide `~/.claude/CLAUDE.md` and is
not repeated here. What follows is this repository only.

@rules/gate.md
@rules/measurement.md
@rules/conventions.md
@rules/smells.md
@rules/data-and-secrets.md
@rules/rough-edges.md
@rules/delegation.md

Anything named `*.local.md` belongs to this working copy and is gitignored:
`CLAUDE.local.md` holds the commit identity, `SMELLS.local.md` holds the smell
audit's findings. `.claude/prompts/` is local for the same reason.

## How this repo is configured for agents

Each extension point holds the kind of thing it is actually for, and nothing is
duplicated between them.

| | |
|---|---|
| `rules/*.md` | Standing constraints that need judgement, `@`-imported above so they always load |
| `tests/test_repo_hygiene.py` | The constraints that do not need judgement, as assertions in the ordinary gate |
| `.claude/commands/` | `/gate` runs the commit gate, `/merge` merges a PR through its checks, `/campaign` runs a measurement safely, `/smell` audits the repo |
| `scripts/merge-pr.sh` | The merge gate: `make merge PR=<n>`. Portable — copy it into any repo |
| `.claude/skills/measure/` | How to tell a real measurement from a clean-looking artefact — loads itself when the task matches |
| `.claude/agents/` | `smell-auditor` detects, `remediation-planner` plans the repairs, `campaign-auditor` judges whether numbers can be trusted — each in its own context |
| `.claude/hooks/` | `guard-forbidden-commands.sh` blocks `docker compose down -v` at `PreToolUse` |
| `.claude/prompts/` | What each subagent was asked and what came back — see `rules/delegation.md` |
| `*.local.md` | Machine-local, gitignored, refused by the pre-commit hook |

**Put every rule at the cheapest layer that can decide it.** A rule stated in
`rules/*.md` is paid for in tokens at the start of every session and enforced in
none of them; the same rule as an assertion costs nothing until it fires. So:

- **A hook** for what git cannot undo. `docker compose down -v` destroys the
  volume holding the decision log every published number was read from. It is a
  pure string match, so `guard-forbidden-commands.sh` settles it instead of hoping
  an agent remembers — registered in `.claude/settings.json`, since a hook file
  alone does nothing.
- **A test** for anything else mechanically decidable —
  `tests/test_repo_hygiene.py`, which runs in `make check` like any other test and
  adds ~2s because it only reads files. Each check carries, in its docstring, the
  incident that used to be a paragraph in `rules/`.
- **A rule file** only for what needs judgement. That is what is left there, and
  what should stay.

Anything recoverable from git stays a convention; a guard is for what git cannot
undo.

## Project overview

An OpenAI-compatible LLM gateway: JWT auth, declarative entitlements, pre-flight
spend admission, per-tenant rate and concurrency limits, routing with circuit
breaking across local Ollama backends, an exact-match cache and a semantic one.

**The proxy is not the contribution — the measurement is.** LiteLLM and Portkey
exist. What this repo claims is a cost and latency study of what a control plane
does to tail latency under pressure, with a working gateway attached so the
numbers mean something. The standing consequence for how work is done here is in
`rules/measurement.md`, and it is the part that is graded.

`NEXT.md` carries current state, an **Open defects** checklist, and what to pick
up next.

## Architecture map

Everything is under `src/llm_control_plane/`. **[`docs/architecture.md`](docs/architecture.md)**
holds the stage-by-stage request path, the failure direction of every dependency
and the decision-log schema; **[`docs/design.md`](docs/design.md)** holds why
each of those went the way it did. Read the first before changing the request
path and the second before arguing with it — they are not restated here, because
a map kept in two places is edited in one.

`service.py` owns the order of the stages, and each placement has a written
reason in its docstring. The two that are load-bearing: the cache sits after
policy so it cannot leak entitlement, and before admission because a hit
performs no inference and has no spend to reserve.

## Dev workflow

```bash
make setup     # venv, deps, and git hooks
make up        # Postgres on 5433, Redis on 6380
make check     # the gate: ruff check . && pytest
make warm      # load the load-test models before measuring anything
make gpu       # what is resident on the card right now
```

The stack ports are non-default **on purpose**. This machine runs other projects'
containers, and binding 5432/6379 would either collide with them or silently
point this gateway at another project's data.

Settings are pydantic-settings with the `LCP_` prefix (`config.py`). Every
setting that encodes a judgement carries a comment explaining its default —
plumbing like `host` and `database_url` does not — and the defaults are
conservative on purpose: the cache and all three limits are off unless asked for.
