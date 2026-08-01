# Semantic cache: measuring the threshold before building the cache

A semantic cache is the first thing in this gateway that can return a **wrong**
answer. Everything else either serves what was asked for or refuses. This layer
serves somebody else's answer because a number said two prompts were close
enough, so the number is measured against labelled data before it is chosen.

```bash
.venv/bin/python -m evals.threshold_sweep --write            # the working configuration
.venv/bin/python -m evals.threshold_sweep --no-lowercase     # reproduces the defect below
.venv/bin/python -m evals.family_similarity --write          # can the campaign corpus hit at all?
```

Needs Ollama on 11434 with `nomic-embed-text` pulled. Nothing here starts a
gateway or touches Redis.

**Two different questions.** The sweep asks *where should the threshold sit*, on
a labelled set built to be adversarial. `family_similarity` asks *can the
campaign's own workload produce a hit*, on the paraphrase families the load test
actually sends — a pre-flight check, run before a campaign rather than before the
feature. Both render prompts exactly as the gateway does, and
`family_similarity` reuses the sweep's `embed_all` so that stays true of both.

## The data

80 pairs in [`prompt_pairs.json`](prompt_pairs.json), half **paraphrases** (same
information need, a hit is correct) and half **near misses** (lexically close,
semantically different — a hit is a wrong answer served with a 200 and nothing
to say so).

The near misses are deliberately adversarial: one-token entity flips, negation,
reversed direction, swapped units, inverse operations. Those are the pairs an
embedding model places closest together, because embeddings encode *topic* far
more strongly than they encode polarity, direction or word order. A set of
comfortable non-matches — "capital of France" against "how to bake bread" —
would separate at any threshold and would set the operating point far too low.

**80 pairs is a small set**, and its composition is 50% adversarial, which real
traffic is not. Read the false-hit column as *"of the near-miss pairs that do
arrive, this fraction gets a wrong answer"*, not as a rate over all traffic. The
set is a worst case by construction; it is not a workload.

## What the measurement found first: the backend was broken

The first run reported cosine **1.000000** for ten near-miss pairs, including
`"What is the capital of Austria?"` against `"What is the capital of Australia?"`.
That is not a similarity, it is an identity — and it was real:

```
cos("Microsoft", "Apple")     = 1.000000   byte-identical vectors
cos("Cat", "Dog")             = 1.000000   byte-identical vectors
cos("Microsoft", "Zanzibar")  = 1.000000   byte-identical vectors
cos("cat", "dog")             = 0.602488   lower case, fine
cos("Microsoft", "microsoft") = 0.432510
```

`nomic-embed-text` is an **uncased** BERT model, and the GGUF tokeniser as
served by Ollama 0.23.2 does not apply the lowercasing normalisation the model
expects. Every capitalised token collapses to the same id. Two prompts differing
only in a capitalised entity are literally the same string by the time the model
sees them, so **no threshold can separate them** — the failure is not a tuning
problem, it is arithmetic.

Lower-casing before embedding fixes it, and `EmbeddingClient.self_check()` now
probes exactly this pair at startup. It is the only failure in the embedding
path that produces *confident wrong answers* rather than no answers, so it is
the only one that gets a probe rather than a counter.

Both arms are kept: [`results/threshold-sweep/nomic-embed-text-as-written.json`](results/threshold-sweep/nomic-embed-text-as-written.json)
is the defect, [`nomic-embed-text.json`](results/threshold-sweep/nomic-embed-text.json)
is the working configuration. A fix that cannot be measured against the defect it
fixes is an assertion, not a result.

## The result, corrected

| population | n | min | p05 | median | p95 | max |
|---|---|---|---|---|---|---|
| paraphrase | 40 | 0.7602 | 0.8564 | 0.9409 | 0.9872 | 0.9895 |
| near miss | 40 | 0.7706 | 0.7725 | 0.8765 | 0.9904 | 0.9932 |
| unrelated | 11245 | 0.3388 | 0.4315 | 0.5179 | 0.6256 | 0.9918 |

Unrelated prompts sit around 0.52 with a p95 of 0.63, so the floor is not the
problem. The problem is that the two populations that matter **overlap almost
entirely**: 0.7602–0.9895 against 0.7706–0.9932. The near misses are not a tail
poking into the paraphrases; they occupy the same range.

**The unrelated maximum of 0.9918 is the labelling's own limit, not a model
result.** The "unrelated" population is every unlabelled prompt combination, and
this pair set reuses topics across pairs, so it contains real relationships
nobody labelled — the top entry is `"What year did the Second World War end?"`
against `"When did the Second World War end?"`, which is a paraphrase that
happens to span two different pairs. The sweep prints the closest such pairs on
every run rather than letting the maximum stand unexplained; the percentiles are
the part of that row worth reading.

| threshold | paraphrases served | near misses served (wrong answers) |
|---|---|---|
| 0.90 | 90.0% (36/40) | 37.5% (15/40) |
| 0.92 | 75.0% (30/40) | 22.5% (9/40) |
| 0.93 | 65.0% (26/40) | 12.5% (5/40) |
| **0.95** | **37.5% (15/40)** | **5.0% (2/40)** |
| 0.97 | 17.5% (7/40) | 5.0% (2/40) |
| 0.99 | 0.0% (0/40) | 5.0% (2/40) |
| 0.995 | 0.0% (0/40) | 0.0% (0/40) |

**There is no threshold on this set that is both useful and safe.** The lowest
threshold with zero false hits is 0.995, and it serves no paraphrases at all —
a cache that never hits. The default is **0.95**, chosen as the knee: it gives
up 62% of the paraphrases it could have served in order to hold the false-hit
rate on an adversarial set to 5%.

The two pairs that survive every useful threshold are the reason:

| similarity | pair |
|---|---|
| 0.9932 | "Convert 32 degrees Celsius to Fahrenheit." / "Convert 32 degrees **Fahrenheit** to **Celsius**." |
| 0.9904 | "Convert 100 USD to EUR." / "Convert 100 **EUR** to **USD**." |

Both are **permutations of the same tokens**. Bag-of-words guards cannot catch
them — the multisets are identical — and neither can a higher threshold, since
they score above every paraphrase in the set. A cache in front of a
unit-conversion or currency workload is unsafe at any setting, and that is a
property of embedding similarity rather than of this implementation.

The cheapest paraphrases are given up for a different reason: "How do I create a
virtual environment in Python?" against "What's the command to make a Python
venv?" scores 0.7602, below where unrelated prompts start to appear. Domain
synonymy ("venv") is not something a general embedding model resolves.

## What this changes about the feature

1. The semantic cache is **off by default**, and turning it on is accepting a
   measured false-hit rate rather than enabling a free optimisation.
2. A semantic hit is **marked differently from an exact hit** on the response,
   with its similarity, so a caller can tell which kind of answer it received.
3. The threshold is configurable per deployment, because the right point depends
   on what a wrong answer costs in that workload — and this table is what an
   operator needs to choose it.

## Re-running against a different embedding model

```bash
.venv/bin/python -m evals.threshold_sweep --model <model> --label <name> --write
```

The interesting comparison is whether a larger or cased model separates the
direction-swap pairs at all. Nothing here assumes `nomic-embed-text`; the sweep
takes ~40 s for 160 prompts on this host, sequentially on purpose so it measures
embedding rather than queueing.
