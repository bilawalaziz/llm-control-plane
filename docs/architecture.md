# Architecture

What the gateway is made of, what each part owns, and why the stages are in the
order they are. The design rationale behind these choices is in
[design.md](design.md); this document is the map.

## Shape

One ASGI process in front of one or more OpenAI-compatible backends, with Redis
for anything that must be atomic across workers and Postgres for the audit
trail.

```mermaid
flowchart LR
    client([Client]) -->|"POST /v1/chat/completions"| gw

    subgraph gw["llm-control-plane"]
        direction TB
        mw["ASGI middleware<br/>trace id · body cap"] --> svc["GatewayService<br/><i>owns stage order</i>"]
    end

    svc <-->|"quota · rate · in-flight<br/>cache · semantic index"| redis[("Redis")]
    svc -->|"one row per request"| pg[("Postgres<br/>decision_log")]
    svc -->|"streaming passthrough"| ollama["Ollama backends<br/>cheap · mid · quality"]
    svc -->|"/metrics"| prom["Prometheus"]
```

Redis holds everything that must be atomic across workers; every check-then-act
against it is a single registered Lua script, because two round trips race.
Postgres holds the decision log — one row per request on **every** terminal
path, including refusals.

## The request path

`service.py` owns the order. Each stage's placement has a written reason in its
docstring; the ones that matter most are called out below.

```mermaid
sequenceDiagram
    autonumber
    participant C as Client
    participant A as app.py
    participant S as GatewayService
    participant R as Redis
    participant U as Upstream
    participant P as Postgres

    C->>A: POST /v1/chat/completions
    A->>A: trace id, body size cap
    A->>S: begin(trace_id, payload)

    S->>S: authenticate (JWT → Principal)
    S->>R: rate limit (token bucket, Lua)
    S->>S: validate
    S->>S: policy → candidate backends
    S->>R: cache lookup (exact, then semantic)

    alt cache hit
        S->>P: decision row (cache_hit)
        S-->>C: replayed response
    else miss
        S->>R: admission (estimate → check-and-reserve)
        S->>R: acquire in-flight slot
        S->>U: stream or complete
        U-->>C: bytes, unbuffered
        S->>R: store in cache, release slot
        S->>P: decision row (settled against real usage)
    end
```

**Auth before validation.** An unauthenticated caller should not be able to
learn the request schema by probing it.

**Rate limit first after identity.** It bounds the gateway itself, so it has to
sit ahead of the work it is protecting.

**Cache after policy, before admission.** After policy so a hit cannot leak an
entitlement the caller does not have; before admission because a hit performs no
inference and so has no spend to reserve.

**In-flight cap after admission, before dispatch.** It bounds the tenant's share
of the backend queue, which only exists once a request is actually going to be
dispatched.

Every pre-dispatch stage sits inside **one** `try` block. A stage outside it
could refuse a request with no decision-log row behind it — and a refusal is the
exact request somebody asks about three days later.

## Modules

| Module | Owns |
|---|---|
| `app.py` | ASGI app, routes, raw middleware (trace id, body cap), header contract |
| `service.py` | Stage order; exactly one decision row per terminal path |
| `auth.py`, `principals.py` | JWT verification; entitlements resolved **server-side**, never from the token |
| `policy.py` | Declarative YAML rules → `Constraints` |
| `router.py`, `breaker.py` | Candidate ordering by `cheapest \| fastest \| quality`; per-backend circuit breaker |
| `cache.py`, `hashing.py` | Canonical request hash, exact-match cache, single-flight lock |
| `semantic.py`, `embeddings.py` | Cosine index over unit-normalised embeddings; in-flight registry for coalescing |
| `estimation.py`, `quota.py`, `cost.py` | tiktoken estimate → atomic reserve → settle against real usage |
| `ratelimit.py`, `concurrency.py` | Token bucket; per-tenant in-flight cap |
| `shed.py` | Shed-to-cheaper, gated on measured quality evidence |
| `upstream.py` | Streaming passthrough and non-streaming completion |
| `db.py`, `metrics.py` | Decision log and schema migration; Prometheus registry |
| `ops.py`, `ops_page.py` | `/ops` read-side view, off by default |

## Failure semantics

The direction each dependency fails in is a deliberate, stated choice:

| Dependency down | Behaviour | Why |
|---|---|---|
| Policy engine | **Fail closed** — the gateway refuses to start on a malformed file | Losing the answer to "who may call what" must deny, never degrade to "no policy" |
| Redis (cache) | Fail open — a cache that is down is a cache that is missing | A caching layer turning into an outage is the most common way this goes wrong |
| Redis (limiters) | Fail open — costs isolation, not availability | A limiter is a fairness mechanism; failing closed converts a Redis blip into a full outage |
| Postgres | Request proceeds; the write failure is counted | Losing the audit trail is bad, dropping the traffic is worse — and the shed rows are counted so a partial sample is visible |
| A backend | Circuit breaker opens after **consecutive** failures; failover to the next candidate | Only possible before the first byte reaches the client |

The breaker's states, and why it is not a rate:

```mermaid
stateDiagram-v2
    [*] --> closed
    closed --> open: consecutive failures ≥ threshold
    open --> half_open: cooldown elapsed
    half_open --> closed: probe succeeds
    half_open --> open: probe fails
    note right of half_open
        Limited probes only.
        Full traffic at a recovering
        backend knocks it over again.
    end note
```

A 4xx from a malformed request does not count as a failure — otherwise one
tenant's bad client trips the breaker for everybody (`counts_as_failure`).

## Streaming and teardown

Streaming is a passthrough: no buffering, so time-to-first-token is the
backend's, not the gateway's. This has one sharp consequence.

`run_stream`'s `finally` runs while the request scope is being torn down, and on
a client disconnect that scope is **already cancelled** — the first `await`
raises immediately and takes every statement after it with it. So the teardown
performs no awaits: the cache write and the slot release go onto detached tasks,
and only `finish`, which suspends nowhere, is awaited, last.

This cost the decision log every disconnected request once already. It is pinned
by `tests/test_streaming_teardown.py`.

Failover is likewise only possible **before the first byte** reaches the client.
After that, the response shape is committed.

## Data

**`decision_log`** — one row per request, written on every terminal path. Beyond
identity (`trace_id`, `principal`, `tenant_id`, `ts`) it records what was asked
versus what happened (`requested_model` / `model` / `backend`, `attempts`), cost
both ways (`est_tokens_in` / `tokens_in` / `tokens_out`, `est_usd_cost` /
`usd_cost`), latency (`latency_ms`, `ttft_ms`), cache outcome (`cache_hit`,
`cache_kind`, `similarity`, `coalesced`), and the decision itself (`decision`,
`matched_rule`, `routing_rule`, `shed_from`, `shed_reason`, `status_code`,
`error`).

Estimate and actual are both stored because the gap between them is the thing
you want when a bill is questioned.

`decision` uses one word per deliberate refusal — `deny_auth`, `deny_policy`,
`deny_quota`, `deny_concurrency`, `deny_rate`, `deny_invalid` — and `error` only
for faults the gateway suffered. Collapsing a working limit into `error` makes a
limit doing its job indistinguishable from an incident in the one place the
difference is recorded.

Schema changes are **additive at startup**: missing columns are added with their
`NOT NULL` and default, backfilling existing rows. Renames and retypes still
need real tooling — see [ops.md](ops.md).

**Redis keyspace** — quota ledger, rate-limit buckets, in-flight counters, cached
responses with single-flight locks, and two vector indexes (the semantic cache,
and the in-flight registry used for coalescing).

## Interfaces

| Endpoint | Purpose |
|---|---|
| `POST /v1/chat/completions` | OpenAI-compatible, streaming and not |
| `GET /healthz` | Liveness |
| `GET /metrics` | Prometheus exposition |
| `GET /ops`, `GET /ops/api/snapshot` | Read-side dashboard, **off by default** — it shows every tenant's spend |

Response headers: `x-trace-id`, `x-lcp-cache` (`hit` / `semantic` / `miss`),
`x-lcp-cache-similarity`, `x-lcp-shed` and `x-lcp-shed-reason`, plus the rate
limit's remaining-budget headers. `x-lcp-allow-downgrade` is a **request**
header: shedding to a cheaper model requires the caller to opt in.

Errors carry one status each: `401` auth, `403` policy, `404` model not
available, `400`/`413` malformed or oversized, `429` quota, rate limit and
tenant-at-capacity, `502` upstream failure, `503` no backend available.

`lcp_stage_duration_seconds` is labelled by stage — `auth`, `ratelimit`,
`policy`, `cache`, `cache_wait`, `semantic`, `admission`, `upstream` — which is
how proxy overhead is resolved per stage rather than end to end. The reason that
matters is in [overhead.md](overhead.md).
