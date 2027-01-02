# Shed-to-cheaper

Built, measured, and refused. Three candidate model pairs were graded against a tolerance fixed before any of them ran, and all three failed — which is the finding.

Part of the [llm-control-plane](../README.md) measurement write-up.

---

### Shed-to-cheaper: measured, built, and refused

The plan for this project said it in one line: *only ship shedding if you first
measure the answer-quality delta on a held-out set.* The measurement was made and
**it refuses the feature**, so the gateway ships with load shedding built, tested
and off. That is the result, not an unfinished edge.

115 machine-graded tasks across four families — no LLM judge anywhere, because a
judge makes the headline number depend on a third model whose own delta nobody
measured. Greedy decoding, so the run reproduces byte-for-byte.

| model | correct | n | accuracy |
|---|---|---|---|
| `phi3:mini` | 106 | 115 | 0.922 |
| `llama3.2:1b` | 85 | 115 | 0.739 |

**delta +0.183, 95% CI [+0.091, +0.274], McNemar p = 0.0001.** Twenty-five of the
twenty-nine disagreements go against the cheaper model and four go the other way.
The tolerance was fixed at 10 points before the first run; the gate compares the
interval's **upper bound**, not the point estimate, so an under-powered eval fails
on width alone. Measuring less must never make shedding easier to turn on.

The loss is not spread evenly, which is why the report breaks it down:

| category | n | `phi3:mini` | `llama3.2:1b` | delta |
|---|---|---|---|---|
| factual | 35 | 1.000 | 0.886 | +0.114 |
| classification | 30 | 0.933 | 0.667 | +0.267 |
| format | 25 | 0.800 | 0.840 | **−0.040** |
| arithmetic | 25 | 0.920 | 0.520 | **+0.400** |

Instruction-following gets *better*. Arithmetic collapses: 25% of 240 answered
"12", 15 minutes in seconds answered "840". An average would have hidden the one
population that is actually harmed, and it is the population most likely to be
parsing the answer programmatically.

**The declared cheap tier never got this far.** `qwen3.5:0.8b` is a reasoning
model — 134 tokens to answer "Paris", 496 to answer "156", and at a 2048-token
ceiling 57 of 115 responses still returned no content at all. Under this
gateway's own 512-token cap it answers roughly half of a trivial set with an
empty string. It is cheaper per 1000 tokens and far more expensive per answer,
which is why the gate checks cost *per answer* and not the rate card.

#### What it does when you force it on

`./loadtest/run_shed.sh` raises the tolerance to 0.30 to open a path the evidence
keeps closed. **That value must not reach a deployment** and the script says so in
its header and its output.

Ten users, 90 s per arm, every request naming `phi3:mini` and consenting to a
downgrade, both models resident, `OLLAMA_NUM_PARALLEL=1`:

| | shedding off | shedding on |
|---|---|---|
| requests completed | 206 | 257 |
| answered by `llama3.2:1b`, as named in the response | 0 | 238 |
| requests/s, from 20 s into the arm | 2.55 | 3.13 |
| p50 | 3800 ms | 3100 ms |
| p95 | 4200 ms | 6700 ms |
| modelled spend per routed request | $0.0000118 | $0.0000099 (−16%) |

**The p95 row is unresolved.** Each arm has one early stall in which nothing
completes: about ten seconds as the off arm starts, and six in the on arm just as
traffic moves to the cheaper model. The cause is unknown, so the slower tail may
be a cost of switching or an artefact of a short run. This is also one run per
arm, off first: read the direction rather than the exact percentages. The cache
was off, answers were capped at 64 tokens, and spend is modelled, never billed.

Raw data: [`shed-20270102`](../loadtest/results/shed-20270102/). The earlier
[`shed`](../loadtest/results/shed/) run shows only that shedding fires:
`phi3:mini` answered both of its arms.

#### Three candidates, and why the answer is not "pick a different pair"

The obvious response to a failed gate is to try another model. Three were
measured against the same 115 tasks:

| pair | delta | 95% CI | verdict |
|---|---|---|---|
| `llama3.2:1b` → `qwen3.5:0.8b` | — | — | disqualified: empty answers under the cap |
| `phi3:mini` → `llama3.2:1b` | +0.183 | [+0.091, +0.274] | over tolerance |
| `llama3.2:3b` → `llama3.2:1b` | +0.148 | [+0.066, +0.230] | over tolerance |

**The cheap side is the anchor.** `llama3.2:1b` scores 0.739, and every partner
that fits alongside it on an 8 GB card beats it by more than a 10-point tolerance
allows — including a model from its own family one size up. Arithmetic is the
recurring hole: 0.520, against 0.760 for the 3B and 0.920 for `phi3:mini`.

So the finding is structural rather than a search that has not finished yet. At
this parameter scale the step between adjacent tiers is a change in capability,
not a discount, and no pairing of them clears a tolerance worth shipping.
Shed-to-cheaper becomes viable when the expensive side is large enough that a
small model is a *near* substitute — which is a hardware statement about this
host, and it is the honest place to stop.

#### The parts worth defending

- **The report decides which pair may be shed**, not a setting. There is no
  `LCP_SHED_FROM_MODEL`, because it would let an operator point shedding at a
  model nobody measured — the whole gate defeated by an environment variable.
- **Two watermarks, never one threshold.** Shedding suppresses the signal that
  caused it, so a single threshold oscillates at the request rate.
- **And a release timer**, because that fix creates the opposite trap: a backend
  with no traffic produces no observations, its rolling p95 freezes above the low
  watermark, and the latch would be permanent. After 30 quiet seconds the old
  latencies are forgotten and a handful of requests go through as a trial, judged
  on their own — the bet the breaker's half-open state already makes. The rest
  stay shed until the trial passes. **Tests cover this; no published run measures
  it on the card yet**, and the run above predates it. Two limits: on a shared
  card a trial can slow the cheaper model too, and callers who do not consent to
  a downgrade keep reaching the backend, so a steady trickle of them means it is
  never quiet and recovery waits for the window to turn over.
- **A named model is not downgraded without `x-lcp-allow-downgrade`.** The router
  treats a named model as a correctness statement rather than a preference, and
  overriding it silently would contradict that in the one case where the caller
  cannot tell: a 200 carrying a plausible answer from something else.
- **The decision log records what answered.** `model` holds the served model and
  `shed_from` holds what was asked for. Leaving the requested model in `model`
  would price a shed request at the rate it was shed away from, so spend shedding
  would save nothing in the one place anybody would check.

Reproduce the measurement with `python -m evals.shed_quality --write` and the
campaign with `SHED_USERS=10 SHED_OUT=<new directory> ./loadtest/run_shed.sh`; at
the default six users this card never crossed the watermark. Raw data for the
measurement: [`evals/results/shed-quality/`](../evals/results/shed-quality/).

