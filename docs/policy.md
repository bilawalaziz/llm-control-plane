# Declarative policy

A hand-rolled rule engine — no OPA, no Casbin — and what evaluating it costs, swept against how many rules there are.

Part of the [llm-control-plane](../README.md) measurement write-up.

---

### Declarative policy: what the rules cost to evaluate

Who may call what is a YAML file, versioned in git, so a change to entitlements
is a reviewable diff. The evaluator is hand-rolled and about a hundred lines —
**OPA and Casbin were both deliberately not used**, because an off-the-shelf
engine turns this into a configuration exercise and moves the semantics into
someone else's documentation.

Four decisions define those semantics, and each is pinned by a test:

- **an explicit `deny` beats an `allow`, wherever either sits in the file.** A
  revocation that a later rule can undo is not a revocation, and first-match-wins
  makes the meaning of a file depend on where somebody pasted a line.
- **no matching rule is a deny.** No implicit wildcard, so a truncated file
  denies everything rather than granting everything.
- **overlapping allows intersect their constraints.** Match a 1024-token rule and
  a 256-token rule and you get 256. Taking the maximum would mean adding a rule
  could only ever widen access.
- **a malformed file stops the gateway.** Absent means "not adopted yet" and
  falls back to the per-principal allow-list; unparseable means the rules cannot
  be trusted, and serving traffic under whatever the last valid state happened to
  be is worse than not serving it. Evaluation failure denies, which is the one
  handler here that turns a fault into a refusal rather than a degradation.

**Delegation is strictly subtractive.** An agent acting for a user presents an
`act` claim (RFC 8693 shaped) and gets the *intersection* of its own grant and
its delegator's — allowed only where both are, constrained by the tighter of each
ceiling. No rule written on the delegate can widen it, because the delegator's
decision is evaluated independently and then intersected. That is also why the
token is allowed to assert the claim at all: there is no value of `act` that
grants anything, so a forged one is not an escalation.

#### The cost, swept against rule count

Evaluation is linear in rules × served models, so one number from one file would
say nothing transferable. 4 users, 30 s per arm, **cache on** with 8 distinct
prompts — the policy stage runs on every request whether it hits or misses, and
serving from cache keeps the GPU's variance out of a microsecond-scale figure.

| rules | requests | policy stage (mean) | auth, for scale |
|---|---|---|---|
| none (allow-list) | 21,643 | **0.0150 ms** | 0.0507 ms |
| 1 | 21,466 | **0.0337 ms** | 0.0511 ms |
| 10 | 21,693 | **0.0359 ms** | 0.0498 ms |
| 100 | 22,960 | **0.0581 ms** | 0.0483 ms |
| 1000 | 17,837 | **0.2978 ms** | 0.0511 ms |

Two components, and they behave differently. **Having an engine at all costs
~0.019 ms** — the jump from the allow-list to a single rule, which is object
construction and the walk setup rather than matching. **Each additional rule
costs ~265 ns**, flat, which is what a linear scan of small tuples should cost.

**At any plausible policy size this is not where your latency is.** A thousand
rules put the stage at 0.30 ms against a gateway baseline of 1.44 ms — the
control arm of the [semantic](semantic.md) campaign, cache off; the
[overhead](overhead.md) campaign measures the same total with the cache on and
gets 4.25 ms — and an
upstream call of ~1200 ms. The sweep's value is knowing where that stops being
true: the cost is linear with no index, so ten thousand rules would be ~3 ms and
would want one. Nothing here is optimised for a scale the project has not reached.

Every arm reports **zero policy denials**, and the summary checks it. A denied
request skips every stage after policy, so an arm quietly refusing its traffic
would be timing a shorter path and reporting it as the same one — the A3 quota
arm's lesson applied before rather than after.

Reproduce with `./loadtest/run_policy.sh`. Raw scrapes:
[`loadtest/results/policy/`](../loadtest/results/policy/). Example rules:
[`config/policy.example.yaml`](../config/policy.example.yaml).

