---
description: Run a measurement campaign safely — warm, verify the workload, then measure
argument-hint: "[arm or script, e.g. evals/run_shed.sh]"
---

Run a measurement campaign for: **$ARGUMENTS**

This repository's claim is the measurement, not the proxy, so a campaign that
produces a plausible-looking table nobody can trust is worse than no campaign.
Work through the checks below **before** starting the run, and stop if one fails.

## Before the run

1. **Is anything else on the GPU?** `make gpu`. One RTX 4060, ~6.0 GB usable
   after the other desktop app's ~2174 MiB. Two Ollama processes evict each other at
   ~54 s per reload with no error, and the benchmark records the reload as its
   own latency. Do not start if something else is measuring.
2. **Warm every model the arm will touch.** `make warm`. Cold measured 54.5 s
   against ~1 s warm.
3. **Can the workload even produce the effect?** Check this explicitly, say what
   you checked, and **commit the script that checked it**.
   `evals/family_similarity.py` is the worked example: without it, a zero
   semantic result would have been indistinguishable from a workload that could
   never have produced a non-zero one. It also scores the population the workload
   must *not* match, which is the half that is usually skipped.
4. **Does each arm assert the thing it exists to observe?** An arm that is
   supposed to see a refusal must fail if no refusal happened. An arm cannot
   detect its own misconfiguration, and three semantic arms once ran 110 lookups
   each, hit nothing, and were reported clean because "misses > 0".

## During

**Never edit a running script**, or any source file while a campaign is running.
Bash reads scripts incrementally, and each arm starts a fresh gateway — so an
edit between arms means different arms ran different code.

## After

- **Count effects from outside the process.** Counters are a report, not ground
  truth: they are incremented after the write awaits, so when those awaits do not
  survive, Redis has the data and the counter does not. Read Redis keys directly.
- **Check `lcp_decision_log_write_failures_total` per arm**, reading it from that
  arm's own `.metrics.txt` rather than from memory. Under a rejection storm the
  writer sheds a large fraction of rows, and reading the log at face value there
  reports a recovery as partial. Use locust's client-side view instead.
- **Say what the workload does not contain.** The semantic campaign has no near
  misses, so it measures the benefit and none of the risk. State that next to the
  number rather than leaving a reader to assume otherwise.
- **Cost is modelled, never billed.** Say "modelled" next to every figure.

Put the result in the README next to the claim it supports, and commit the raw
output under `loadtest/results/` — including runs that failed, with their
post-mortem. A campaign that was thrown away is part of the record of how the
number was arrived at.
