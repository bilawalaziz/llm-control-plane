# Semantic coalescing

**The question.** A paraphrase arrives while a near-enough request is already
generating. Does it wait for that answer, or start a second generation?

The semantic cache structurally cannot answer this. Nothing is stored until the
leader finishes, so anything arriving mid-generation misses the index by
construction. Coalescing is the layer that closes that window: the leader
announces itself in an in-flight vector registry as it starts, and a later
arrival that is near enough waits instead of generating.

Until this campaign the feature had a unit test behind it and a README claim.
This is the measurement.

## What varies, and why it is arrival timing

Every other campaign here varies volume or repeat rate. This one varies
**arrival spread**, because that is the only thing coalescing responds to. The
registry is announced *after* the leader starts generating, so requests arriving
genuinely together all find it empty and all generate. Run at a single spread,
this campaign would have confirmed whichever half of that behaviour the spread
happened to land on.

**The workload fires in waves.** All users wake on the same wall-clock boundary,
each takes a different wording of the same question, and the wave ends before the
next begins. One family per wave, used once per arm — a family asked twice would
be answered by the semantic *cache* on its second outing, which is a different
feature and would inflate this one's result. Five users, five wordings, seven
usable waves: **35 requests per arm**, and the runner refuses to continue if an
arm does not produce them.

## A control at every spread

The first version of this ran one control, at the middle spread, reasoning that
with coalescing off every request generates either way so arrival timing cannot
matter.

**It does matter, and the control itself proves it.** The semantic cache is on in
every arm — it has to be, the registry lives inside that layer — so whether a
paraphrase finds a stored answer depends entirely on whether the leader finished
before it arrived. With coalescing off, generations fall from 35 to 24 to 18 as
the spread widens. A 0 ms arm compared against a 250 ms control would have
measured the spread as much as the feature.

So every spread is run twice, and each treated arm is compared only against the
control that shares its timing.

## Generations performed

The number that matters is **how many generations the backend actually
performed**, read from the decision log rather than from the gateway's own
counters. A coalesced follower and a semantic cache hit both return quickly; only
one of them is this feature.

| arm | coalescing | stagger | requests | generations | coalesced | semantic hits |
|---|---|---|---|---|---|---|
| off-000 | off | 0 ms | 35 | **35** | 0 | 0 |
| off-250 | off | 250 ms | 35 | **24** | 0 | 11 |
| off-500 | off | 500 ms | 35 | **18** | 0 | 17 |
| on-000 | on | 0 ms | 35 | **25** | 10 | 0 |
| on-250 | on | 250 ms | 35 | **18** | 7 | 10 |
| on-500 | on | 500 ms | 35 | **18** | 0 | 17 |

| stagger | off | on | avoided | change |
|---|---|---|---|---|
| 0 ms | 35 | 25 | 10 | −28.6% |
| 250 ms | 24 | 18 | 6 | −25.0% |
| 500 ms | 18 | 18 | 0 | +0.0% |

## What this found

**The two layers cover disjoint windows, and coalescing is worth most exactly
where the cache is worth nothing.** At 0 ms the cache serves 0 of 35 and
coalescing serves 10. At 500 ms coalescing serves 0 and the cache serves 17. At
250 ms both fire, 7 and 10. They are not redundant and they are not additive —
they are two halves of one behaviour, split by whether the leader has finished.

**The real effect is that cost stops depending on arrival timing.** With
coalescing off, the same 35 requests cost 35, 24 or 18 generations depending only
on how they happened to arrive — a factor of two, driven by something no operator
controls. With it on: 25, 18, 18. The feature does not so much reduce the average
as remove the worst case.

**It also lowers latency, because the backend serialises.** Fewer generations
means a shorter queue for the ones that remain (end-to-end p95, from the locust
CSVs):

| stagger | off | on |
|---|---|---|
| 0 ms | 1900 ms | 1500 ms |
| 250 ms | 700 ms | 610 ms |
| 500 ms | 540 ms | 540 ms |

Zero failures in all six arms. This is the same queueing argument
[caching](caching.md) makes at larger scale, and it is why the 500 ms arm shows
nothing: there was no queue left to shorten.

**"Best effort" was too pessimistic a description.** The README and
[design](design.md) said two paraphrases arriving genuinely simultaneously both
find an empty registry and both generate. Pairwise that is true. In aggregate it
badly understates the feature: the 0 ms arm is where it did the *most* work, 10
of 35. Natural jitter between five concurrent HTTP requests is enough for a
leader to announce before its followers check.

**The 0 ms arm is a race, and it is the only one that moves between runs.** Two
full replicates of these six arms were run. Five arms reproduced exactly —
`off-000` 35, `off-250` 24, `off-500` 18, `on-250` 18 with 7 coalesced, `on-500`
18 with 0. `on-000` gave 21 generations with 14 coalesced in the first and 25 with
10 in the second. That spread is the finding, not noise around a true value: at
0 ms whether a given follower coalesces is decided by scheduling.

## Honesty about this campaign

**35 requests per arm.** The counts are small and whole; a difference of one or
two generations is not a result. The claims above rest on differences of 6 to 10
and on the direction being consistent across two replicates.

**The corpus contains no near-misses.** Every wording within a family is
genuinely equivalent, so this measures the *benefit* of coalescing and none of
the *risk*. A follower is served an answer to a question it did not ask, at 0.95
similarity, and the false-hit rate for that lives in [semantic](semantic.md) —
measured on a labelled set, not here.

**A coalesced follower's TTFT is the leader's total latency.** Live chunk relay
to followers is not built. The p95 table above is total latency, where
coalescing helps; a follower's time to *first* token is worse than generating
would have been on an idle backend.

**Off by default**, like the semantic cache and shedding. It can serve an answer
nobody asked for, and 0.95 is a knee rather than a safe point.

**Laptop-class, shared hardware.** One RTX 4060, 8188 MiB, of which ~2174 MiB is
permanently held by an unrelated process. `llama3.2:1b` and `nomic-embed-text`
were resident and warm for every arm; per-arm GPU state is captured next to the
numbers.

## Raw output

`loadtest/results/coalesce/` — six arms, each with locust CSVs, a Prometheus
scrape, a gateway log and its own `*.env.txt`. `arms.json` holds the time window
each arm was measured over; `summary.md` is the table above, regenerated by
`loadtest/summarize_coalesce.py`.

Superseded runs are kept rather than deleted:

| directory | what it was |
|---|---|
| `coalesce-noenv-20260802/` | the second replicate, identical design, missing only the per-arm environment capture |
| `coalesce-single-control-20260802/` | four arms with one control at 250 ms — the design error described above |
| `coalesce-invalid-20260802/` | **measured nothing**: a locust task overridden without `@task` ran the parent's random-prompt loop, 79,304 requests against a predicted 35, and still printed a clean table |

That last one is why `run_coalesce.sh` now asserts its own request count. The
defect was invisible in every artefact the run produced — the tables, the CSVs
and the metrics scrape were all well-formed. Only the decision log, read against
what the workload was supposed to issue, showed it.

Reproduce with `./loadtest/run_coalesce.sh` after `make up` and `make warm`.
