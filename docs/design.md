# Design decisions

Each entry is a decision that could reasonably have gone the other way, the
reason it went this way, and what it costs. Where a decision was settled by a
measurement, the campaign is linked. [architecture.md](architecture.md) is the
map; this is why the map looks like that.

## 1. Entitlements are resolved server-side, never read from the token

A JWT carries a *subject*. What that subject may do is looked up in
`config/principals.json` at request time.

Putting quotas or model lists in the token means a forged or stale token grants
whatever it claims, and revocation waits for expiry. Delegation is strictly
subtractive for the same reason: a delegated token can only narrow what its
parent held, so a forged claim cannot escalate.

**Costs:** a store lookup on every request, and entitlement changes need a
reload rather than a new token.

## 2. Policy fails closed; limiters fail open

Losing the answer to "who may call what" must **deny**. A malformed policy file
stops the gateway rather than degrading to "no policy" — a gateway that silently
serves everything is worse than one that is down, because nothing alerts.

Losing a limiter should cost **isolation, not availability**. A rate limiter is
a fairness mechanism; failing closed converts a Redis blip into a full outage.

Both directions are asserted in tests, because a fail-open path is exactly the
one that is never exercised in normal operation.

## 3. Deny beats allow, and no match is a deny

Four rules, chosen so that adding a rule can never widen access:

- an explicit `deny` beats an `allow` wherever either appears;
- no matching rule is a deny — there is no implicit wildcard;
- a caller matching several allows gets the **tightest** of each constraint;
- a file that does not parse stops the gateway.

The intersection rule is the load-bearing one. With union semantics, a
tenant-wide baseline rule would silently widen a deliberately narrow key.

**No globs, no regex.** Names are exact or the literal `*`. A policy language
whose match expressions need their own test suite has moved the risk rather than
removed it. Measured cost of the policy stage: about 0.03–0.06 ms for up to 100
rules, 0.30 ms at 1,000 — see [policy.md](policy.md).

**Rules live in YAML in git, and the admin panel does not undo that.** The reason
for the file is that a change to who may call what stays a reviewable diff. A
panel editing live objects would contradict it, so the panel writes the file and
reloads from what it wrote — it can do nothing a `git diff` cannot show. What it
adds is the impact of a change, computed before the change: see
[admin.md](admin.md).

## 4. One orchestrator owns the stage order

`service.py` knows the order of every stage and every terminal path writes
exactly one decision row. The alternative — each route handler doing its own
sequencing — is how audit logs end up with holes in exactly the cases you needed
them for.

Concretely, every pre-dispatch stage sits inside one `try`. A stage outside it
can refuse a request with no row behind it.

## 5. The cache sits after policy and before admission

**After policy**, so a hit cannot serve an answer the caller is not entitled to.
Caching in front of authorisation is the classic way a proxy leaks across
tenants.

**Before admission**, because a hit performs no inference and so has no spend to
reserve. Reserving first would make cache hits cost quota.

## 6. Cache scope defaults to per-tenant

A global cache raises the hit rate and lowers modelled cost. It is still the
wrong default: whether tenant A's answer may be served to tenant B is a
data-governance question, and a gateway should not answer it silently on their
behalf. `LCP_CACHE_SCOPE=global` opts in, and every reported hit rate states the
scope it was measured under.

## 7. Every check-then-act against Redis is one Lua script

Quota, rate limit, in-flight count and the cache lock are each a single
registered script. Two round trips race across workers, and a quota that races
is a quota that does not exist. Follow `register_script` rather than adding a
second pattern.

## 8. Three limits, because they bound three different resources

`quota.py` bounds spend, `concurrency.py` bounds a tenant's share of the backend
queue, `ratelimit.py` bounds its share of the gateway. They are not
substitutes, and the campaign measured each against the others rather than
asserting they were complementary:

- a spend ceiling did **not** protect the victim's latency (p95 780 ms → 5800 ms);
- only the in-flight cap recovered it;
- only the rate limit kept a rejection storm out of the pipeline — and it
  **relocates** that cost rather than removing it.

Full numbers in [isolation.md](isolation.md).

## 9. Three layers can serve an answer other than the one asked for — all default off

The semantic cache, semantic coalescing and shedding each accept a measured
error rate in exchange for cost or latency. That is an operator's decision, not
a flag to flip, so each is off unless asked for.

The semantic threshold was measured **before** the layer was built: paraphrases
and adversarial near-misses overlap almost entirely, and 0.95 is a knee rather
than a safe point ([semantic.md](semantic.md)). Shedding additionally requires
the caller to opt in per request (`x-lcp-allow-downgrade`) and refuses to arm at
all unless committed quality evidence clears its tolerance
([shedding.md](shedding.md)).

## 10. Streaming is a passthrough, and teardown performs no awaits

No buffering, so TTFT is the backend's rather than the gateway's. The
consequence is that `run_stream`'s `finally` runs inside an already-cancelled
scope on a client disconnect: the first `await` raises and skips everything
after it.

So the cache write and slot release go onto **detached tasks**, and only
`finish` — which suspends nowhere — is awaited, and last. This cost the decision
log every disconnected request once already.

The same fact is why failover is only possible before the first byte reaches the
client: after that the response shape is committed.

## 11. Raw ASGI middleware, not `BaseHTTPMiddleware`

`BaseHTTPMiddleware` wraps the response in a task that cancels streaming cleanup
— the same class of bug as §10, arriving from the framework instead of the
application. The trace-id and body-cap middleware is written as raw ASGI for
that reason.

## 12. The circuit breaker counts consecutive failures, not a rate

Tripping on the first failure makes one unlucky timeout take a healthy backend
out of rotation, and under the queueing this project measured, that turns a slow
backend into a dead one. `half_open` admits strictly limited probes: reopening
to full traffic is how a recovering backend gets knocked over again. A 4xx from
a malformed request does not count, or one tenant's bad client trips the breaker
for everyone.

## 13. Estimate and actual are both recorded

Admission reserves against a tiktoken estimate; settlement reconciles against
real usage, priced at the model that **actually answered**. Both numbers are
stored, because the gap between them is what you want when a bill is questioned.

Pricing at the model the caller *named* was a real defect: it billed failed-over
requests at the tier they failed away from, billed cache hits for tokens nobody
generated, and priced an unnamed model at zero.

## 14. Refusals get their own vocabulary

`deny_auth`, `deny_policy`, `deny_quota`, `deny_concurrency`, `deny_rate`,
`deny_invalid` — and `error` only for faults the gateway suffered. Collapsing a
deliberate refusal into `error` makes a working limit indistinguishable from an
incident in the one place the difference is recorded. `TenantAtCapacity` did
exactly that until it got its own branch.

## 15. Schema migration is additive only

Missing columns are added at startup with their `NOT NULL` and default,
backfilling existing rows; Postgres 11+ does that without a table rewrite.
Renames, retypes and data migrations are deliberately **not** attempted — an
in-process migrator that tries them is one that can destroy a decision log
nobody can regenerate. Where that boundary sits is in [ops.md](ops.md).

## 16. The ops view is off by default and marks its own snapshot partial

It shows every tenant's spend, which is not a thing to expose by accident. It
also reports when the decision log has shed rows — which it does hardest during
the incidents somebody opens it to understand. A dashboard that hides its own
sampling is one that gets quoted as if it were complete.

## What was deliberately not built

- **Live chunk relay to coalesced followers.** A follower's TTFT is the
  leader's *total* latency, not the leader's TTFT.
- **A connection-level limit in front of the process.** A rate limit inside the
  gateway relocates a storm's cost; bounding the floor needs something upstream.
- **Cross-prompt coalescing that is not best-effort.** Two paraphrases arriving
  genuinely simultaneously both find an empty registry and both generate.
  Closing that means holding a lock across the embedding — the cost this layer
  exists not to pay twice. Measured, that pairwise limit costs less than it
  reads: at 0 ms designed spread coalescing still absorbed 10 of 35 requests,
  more than at any wider spread, because jitter between concurrent HTTP requests
  is enough for a leader to announce. See [coalescing](coalescing.md).
