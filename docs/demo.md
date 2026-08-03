# Seeing it work

Five minutes, from a clone to a gateway answering requests with every decision
visible. Part of the [llm-control-plane](../README.md) write-up; this document is
the demo, not a measurement — `rules/measurement.md` governs those, and nothing
here is controlled well enough to be quoted.

---

## Start it

```bash
make setup && make up     # venv, config from the tracked examples, Postgres + Redis
make warm                 # load the models before anything asks for one
make run                  # the gateway on 8080, with /ops enabled
```

`make setup` writes `config/principals.json` and `config/policy.yaml` from the
tracked examples if they are absent, and never touches them if they are not.
Both are gitignored: they are a working copy's own entitlements and rules.

**`make warm` is not optional if you care what the latency looks like.** A cold
Ollama call measured **54.5 s** on this host against ~1 s warm, and an unwarmed
first request reports the model load as its own latency — which is exactly what
the ops page then shows as a p95.

### Without a GPU

```bash
make run-stub
```

Same gateway, pointed at the fake backend `tests/` already uses. Auth, policy,
admission, the three limits, the caches, the decision log, `/ops` and `/metrics`
are all real; only the generation is invented. Two things cannot be demonstrated
this way, and the demo says so when it reaches them: a **semantic** cache hit
needs a real embedding model (the stub's vectors are pseudo-random per text, so
two questions are near-orthogonal by construction), and an **answerless 200**
needs a model whose reasoning preamble can exhaust the cap.

## Watch it

```bash
make observe    # Prometheus on 9390, Grafana on 3300
```

Grafana opens straight onto the dashboard — no login, no data source to add.
`make demo` in another terminal fills it.

**Prometheus runs with host networking**, deliberately. The gateway binds
`127.0.0.1`, which is the right default for something that fronts other people's
traffic, and a bridged container cannot see a loopback listener at all: the
target sits `down` with a timeout and every panel is empty with nothing to say
why. Running the scraper on the host network means nothing about the gateway has
to change for a demo.

## Drive it

```bash
make demo
```

Six steps, each provoking one decision. An empty dashboard demonstrates nothing,
and one showing only successes demonstrates half of it.

| Step | What it shows |
|---|---|
| **1. Ordinary traffic** | Two tenants, two models, one request that names no model and lets routing choose |
| **2. The same question twice** | The second is served from the cache: `x-lcp-cache: hit`, no model runs, nothing is spent |
| **3. A question with the same meaning** | The exact cache cannot match a paraphrase. The semantic cache can — and it is the only layer here that can be *wrong*, so it is off unless asked for |
| **4. A model this credential may not use** | 403 from policy, before anything is spent. Not 429: the call is not permitted, not deferred |
| **5. A burst** | The example rules cap `acme-batch` at two in flight; six of eight come back 429. A spend ceiling would not have stopped this — a neighbour feels queue occupancy, not budget |
| **6. Too small a budget to answer within** | A reasoning model spends its cap thinking. The tokens are real and so is the charge, so it is counted rather than turned into an error |

Every prompt carries a per-run id, so a second run is not a wall of cache hits.

## What you are looking at

### `/ops` — what the traffic did

![The operator view](img/ops.png)

Five headline numbers, then the tables they came from. `Refused by a limit` is
coloured only when it is non-zero: a refusal is a limit doing its job, and the
count is worth seeing rather than worth alarming about.

The page marks its own snapshot **partial** when the decision log has shed rows —
which it does hardest during the incidents somebody opens the page to understand.
It is off by default, because it shows every tenant's spend in one table.

Tenant names link through to one tenant's traffic and the limits **actually being
enforced** on each of its credentials, which is not the same as what the
principal file says: a ceiling can come from the entitlement, from a policy rule,
or from the service default.

![One tenant's traffic and its enforced limits](img/ops-tenant.png)

### Grafana — the same thing over time

The dashboard leads with the five numbers a non-engineer asks for — how much
traffic, how much of it avoided a model, how long an answer took, what it would
have cost, how much was refused — and then resolves each into a time series:
outcomes stacked by decision, latency quantiles, cache and semantic events, spend
and in-flight per tenant, breaker state, and the per-stage breakdown that shows
the gateway's own ~10 ms.

Every USD figure on it says **modelled, never billed**, including in a test. The
models run locally, real spend is zero, and a dashboard is the artefact most
likely to end up screenshotted into a slide where the caveat cannot follow it.

**A screenshot of it is not committed here**, because headless Chromium on this
host renders the Grafana app shell and then nothing — the only clue is a
deprecation notice about software WebGL, and `--enable-unsafe-swiftshader` does
not change it. What *is* verified is the substance: every panel query was run
against Prometheus with real traffic behind it, and a test holds every `lcp_*`
name the dashboard uses against the metric registry.

### `/metrics` — the raw series

What both of the above are built from, and the only interface here that is
stable enough to point your own monitoring at.

## Try the API

- [`api/openapi.json`](../api/openapi.json) — import into Postman or Insomnia.
  Exported from the app by `make openapi`, and a test fails while the file and
  the app disagree.
- [`api/gateway.http`](../api/gateway.http) — the same requests for the VS Code
  REST Client or a JetBrains IDE, including the refusals. Every path in it is
  checked against the routes the app serves.

Mint a caller credential with `.venv/bin/python scripts/mint_token.py acme-prod`.
Entitlements are resolved server-side, so the token names a subject and proves
nothing else.

**One request in that file edits your working copy**: `POST /admin/api/apply`
writes `config/policy.yaml`. Point a gateway you intend to write to at a scratch
directory with `LCP_POLICY_FILE` and `LCP_PRINCIPALS_FILE`.

## Stopping

```bash
make observe-down   # Prometheus and Grafana; the gateway and its data are untouched
make down           # Postgres and Redis, keeping the volume
```

Never `docker compose down -v`: that volume holds the decision log every
published number was read from.
