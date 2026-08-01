# CLAUDE.md

Guidance for Claude Code (and any agent) working in this repository.

**Rules live in two places.** Anything that holds across every repo on this
machine — commit discipline, PR flow, never-destroy, the GPU budget, recording a
finding before fixing it — is in the account-wide `~/.claude/CLAUDE.md` and is
not repeated here. What follows is this repository only.

@rules/gate.md
@rules/measurement.md
@rules/conventions.md
@rules/data-and-secrets.md
@rules/rough-edges.md

`CLAUDE.local.md` holds the commit identity and is gitignored.

Two of those rules are prohibitions a string match can settle, so they are
**enforced rather than trusted**: `.claude/hooks/guard-forbidden-commands.sh`
blocks `ruff format` and `docker compose down -v` at `PreToolUse`, registered in
`.claude/settings.json`. There are deliberately no `commands/`, `skills/`,
`agents/` or `workflows/` here — nothing in this repo's guidance is shaped like
an on-demand task or a sequenced procedure, and inventing one to fill a folder
would be worse than the empty folder.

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

Everything is under `src/llm_control_plane/`. The request path, in order:

| Stage | Module | Notes |
|---|---|---|
| trace id, request size cap | `app.py` | raw ASGI middleware; `BaseHTTPMiddleware` cancels streaming cleanup |
| auth | `auth.py`, `principals.py` | JWT in, entitlements resolved **server-side** from `config/principals.json` |
| rate limit | `ratelimit.py` | token bucket, Lua, **first** after auth — it bounds the gateway itself |
| policy / model selection | `policy.py`, `service.py`, `router.py` | declarative YAML rules (deny beats allow, no match denies), then ordering by `cheapest \| fastest \| quality` |
| cache | `cache.py`, `hashing.py`, `semantic.py`, `embeddings.py` | exact match then semantic, per-tenant by default, single-flight via a Redis lock |
| admission | `estimation.py`, `quota.py`, `cost.py` | tiktoken estimate → atomic Redis check-and-reserve → settle against real usage |
| in-flight cap | `concurrency.py` | after admission, before dispatch; **fails open** |
| shedding | `shed.py` | built, and refuses to arm on this hardware's measured delta |
| dispatch | `upstream.py`, `breaker.py` | streaming passthrough, no buffering; per-backend breaker |
| record | `db.py`, `metrics.py` | exactly one decision-log row per request, on every terminal path |
| *(read-side)* | `ops.py`, `ops_page.py` | `/ops` dashboard, **off by default** — it shows every tenant's spend |

`service.py` owns the order of the stages, and each placement has a written
reason in its docstring. Read those before moving anything: the cache sits after
policy so it cannot leak entitlement, and before admission because a hit performs
no inference and has no spend to reserve.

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

Settings are pydantic-settings with the `LCP_` prefix (`config.py`); every one
carries a comment explaining the default, and the defaults are conservative on
purpose — the cache and all three limits are off unless asked for.
