# The semantic cache

The only layer here that can return a *wrong* answer, so the threshold was measured before the feature was built. Includes the three defects the work uncovered — two of them invisible from outside the process.

Part of the [llm-control-plane](../README.md) measurement write-up.

---

### Semantic cache: what it buys, what it costs, and what it can get wrong

The exact-match cache asks whether anyone sent *this request* before. The
semantic cache asks whether anyone sent a request that **means** the same thing.
That makes it the only layer in this gateway that can return a **wrong answer**,
so the threshold was measured against labelled data before the cache was built —
[`evals/README.md`](../evals/README.md) — on the same principle that put the load
test before the routing logic.

#### The threshold is not a tuning knob, it is a risk setting

80 labelled pairs: 40 paraphrases where a hit is correct, 40 near misses where a
hit is a wrong answer served with a 200 and nothing to say so. The near misses
are deliberately adversarial — entity flips, negation, reversed direction,
swapped units — because those are the pairs embeddings place closest together.

| threshold | paraphrases served | near misses served (**wrong answers**) |
|---|---|---|
| 0.90 | 90.0% | 37.5% |
| 0.93 | 65.0% | 12.5% |
| **0.95** (default) | **37.5%** | **5.0%** |
| 0.99 | 0.0% | 5.0% |
| 0.995 | 0.0% | 0.0% |

**There is no threshold on that set that is both useful and safe.** Paraphrases
span 0.760–0.990 and near misses 0.771–0.993 — the populations overlap almost
entirely. The lowest threshold with zero false hits serves no paraphrases at all.
The two pairs that survive every useful threshold are *permutations of identical
tokens* — "Convert 32 °C to °F" against "Convert 32 °F to °C" at 0.9932, "100 USD
to EUR" against "100 EUR to USD" at 0.9904. No bag-of-words guard catches those
(the multisets are equal) and no higher threshold does either. **A cache in front
of a unit-conversion or currency workload is unsafe at any setting.**

That is why the layer is off by default, why a semantic hit is marked
`x-lcp-cache: semantic` with its similarity on the response rather than passed
off as an ordinary hit, and why the decision log gained `cache_kind` and
`similarity` columns.

#### What it does to real traffic

Eight questions, five wordings each — 40 distinct cache keys for 8 information
needs. 4 users, 45 s per arm, fresh gateway and flushed state per arm,
`llama3.2:1b`, embeddings from `nomic-embed-text` on the same GPU.

| threshold | requests served | exact hits | semantic hits | **distinct answers generated** | modelled USD avoided |
|---|---|---|---|---|---|
| off (control) | 461 | 334 | 0 | **33** | $0.0033 |
| 0.90 | 1018 | 351 | 555 | **14** | $0.0088 |
| 0.93 | 896 | 322 | 463 | **15** | $0.0078 |
| 0.95 | 552 | 214 | 221 | **18** | $0.0043 |

Cost is **modelled, never billed**, and this run predates the 2026-08-01 pricing
fix, so the USD column is a floor rather than a total — see
[Honesty of these numbers](../README.md#honesty-of-these-numbers). It is the
weakest column here in any case; read the next one instead.

**Read the "distinct answers" column, not the request count.** The backend
generated 33 different answers in the control and 14 at 0.90 — the paraphrases
collapsed onto each other, which is precisely what the feature is for.

**Total upstream calls barely moved** (121 → 111), and that is not a
disappointment, it is the closed loop showing through: every arm has four users
with zero think time, so faster responses immediately become *more* requests
rather than less backend work. The arm served 2.2× the traffic from the same
backend effort. On an open-loop workload the same effect appears as fewer calls
instead; measuring it as "upstream calls saved" here would have understated it,
which is why the raw key count from Redis is the column that means something.

#### What it costs, and this is the headline

| threshold | auth | policy | cache | **semantic** | of which embedding | admission | gateway total |
|---|---|---|---|---|---|---|---|
| off (control) | 0.064 | 0.013 | 0.348 | **0.000** | 0.000 | 1.015 | **1.44 ms** |
| 0.90 | 0.074 | 0.014 | 0.315 | **18.810** | 18.095 | 1.046 | **20.26 ms** |
| 0.93 | 0.074 | 0.014 | 0.316 | **19.108** | 18.369 | 1.122 | **20.63 ms** |
| 0.95 | 0.074 | 0.014 | 0.329 | **18.908** | 18.185 | 1.080 | **20.41 ms** |

Milliseconds, mean, per stage. **The semantic layer makes the gateway roughly
14× more expensive per request** — 1.44 ms to 20.4 ms — and ~95% of that is one
embedding round trip. It is paid on **every exact miss**, including the ones that
go on to miss semantically too, so it is charged to the requests it fails to help
as well as the ones it serves.

That trade is only worth it when the backend is slow relative to 18 ms, which
here it is by two orders of magnitude (a miss is ~1 s on a serialising GPU). In
front of a fast backend the arithmetic inverts. The embedding model also costs
**567 MiB of a ~6.0 GB budget** — it competes for the card with the models it is
avoiding calls to.

**Concurrent identical prompts used to pay for that round trip once each.** The
gateway embeds *before* it takes the cache's single-flight lock, so the lock
coalesced the upstream generation and did nothing about the embedding: measured
through a live gateway, 8 concurrent identical misses produced **one generation
and eight embedding round trips**. Since the embedding is ~95% of the layer's
cost, the duplicates were most of the bill — and they arrive together exactly
when the backend is busiest. `EmbeddingClient` now runs one call per prepared
text at a time and the same measurement gives **one generation and one
embedding**; `lcp_embedding_coalesced_total` counts the calls that joined
another. **The table above is unchanged and was not re-run:** it is a
single-user-per-prompt workload, so it never paid this cost and cannot show its
removal. In-process, like the router's latency window — coalescing through Redis
would need a round trip to save a round trip.

#### Honesty about this workload

**It contains no near misses.** Every prompt family is genuinely equivalent, so
this campaign measures the *benefit* and none of the *risk*; the 5% false-hit
rate at the default threshold comes from the labelled set, not from here. A
campaign that mixed them would be measuring two things at once and reporting
neither well.

**Could this workload have produced a hit at all?** Asked before the campaign
ran, because a zero result from a corpus whose paraphrases never converge is
indistinguishable from a broken cache. Eight families, five wordings each, 80
same-family pairs and 700 cross-family, rendered exactly as the gateway renders
them — `evals/family_similarity.py`, raw output in
[`family-similarity/nomic-embed-text.json`](../evals/results/family-similarity/nomic-embed-text.json):

| threshold | same-family pairs clearing it | cross-family pairs clearing it |
|---|---|---|
| 0.90 | 73.8% (59/80) | **0%** (0/700) |
| 0.93 | 61.3% (49/80) | **0%** (0/700) |
| **0.95** | **35.0% (28/80)** | **0%** (0/700) |

So the workload can produce hits, and at the operating point roughly a third of
its paraphrase pairs are close enough — which is why the table above shows the
families collapsing rather than one prompt per answer.

Two things this says that the aggregate hides. **The populations do technically
overlap**: the lowest same-family pair scores 0.7855 and the highest
cross-family pair 0.7929, so full separation does not hold. But that crossing
sits far below any usable threshold — at 0.90 and above, *no* cross-family pair
clears, and the overlap involves the loosest paraphrases rather than the tightest
non-matches. And **the per-family spread is wide**: family 5 ("read replica")
clears 0.95 on 2 of its 10 pairs, family 2 and 4 on 5. An aggregate would have
hidden a family that never converges, which would depress the campaign's hit rate
for a reason having nothing to do with the cache.

This check was quoted in the repo's own rules for weeks with **no committed
script behind it**. The numbers turned out to be right to within a rounding —
and that was luck, not evidence. Unverifiable is unusable.

#### Two defects this found, both invisible from the outside

**The embedding backend could not tell prompts apart.** `nomic-embed-text` served
as GGUF through Ollama 0.23.2 does not apply the uncased-BERT lowercasing the
model expects, so **every capitalised token collapses to the same id**:
`cos("Cat","Dog") = cos("Microsoft","Zanzibar") = 1.000000`, byte-identical
vectors. "What is the capital of Austria?" and "…Australia?" were literally the
same string by the time the model saw them, and **no threshold can separate
identical vectors.** Lower-casing fixes it (1.000000 → 0.779). A startup canary
now probes exactly that pair and the gateway **refuses to arm the semantic cache
if it fails** — every other dependency here fails towards less service, this one
fails towards confident wrong answers, so it fails closed.

**The index was never written.** The first two campaigns reported *zero* semantic
hits across all six arms. The gateway's own counters looked plausible; counting
keys in Redis from outside the process did not — `cache_keys=39,
semantic_partitions=0`. The cache store was awaited inside the streaming
generator's `finally`, which runs during request teardown: `cache.put` issued its
Redis SET and went no further, so the exact cache filled up and looked perfectly
healthy while `index.add`, the next statement, ran **once in ~450 opportunities**.
Every semantic arm searched an empty index and paid ~32 ms per request to do it.
The store is now scheduled as its own task so the teardown performs no awaits.

Both failures produced clean-looking tables, which is why every arm now counts
keys directly from Redis and the summary refuses to call an arm "clean" when it
recorded zero semantic hits or indexed nothing.

Reproduce with `./loadtest/run_semantic.sh`. Raw scrapes, CSVs and key counts:
[`loadtest/results/semantic/`](../loadtest/results/semantic/). Threshold sweep:
`.venv/bin/python -m evals.threshold_sweep --write`.

