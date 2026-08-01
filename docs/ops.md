# The ops view

A read-only dashboard, off by default because it shows every tenant's spend, and honest about a decision log that sheds rows under exactly the incidents somebody opens it to understand.

Part of the [llm-control-plane](../README.md) measurement write-up.

---

### The ops view

`/ops` is a single self-contained page polling `/ops/api/snapshot`: tenant spend
against quota, per-model p50/p95/p99, breaker state lights, decisions by outcome,
and the cache split by kind. No template engine, no static directory, nothing
fetched from a CDN — an ops page that goes blank when the network is unhappy is
backwards, since the network being unhappy is when you want to look at it.

**It is off by default** (`LCP_OPS_DASHBOARD_ENABLED`). The page shows every
tenant's spend and volume in one table, which is exactly the cross-tenant view
the rest of the gateway works to prevent. When disabled the routes are not
registered at all rather than registered and returning 404 — a route that 404s
still appears in the schema and tells a prober what this deployment could be made
to expose. It carries no authentication of its own: the JWTs here identify
callers, not operators.

**It says when it is looking at a partial sample.** The decision-log writer sheds
rows under load — **121,880 of 186,382 (65%)** in the in-flight-capped storm arm
([isolation](isolation.md)) — and it sheds hardest during exactly the incidents
this page exists for. A non-zero drop count puts a banner at the
top stating that every number below is a floor rather than a total. Rendering a
floor as a total would produce confident wrong conclusions, which is worse than
an obvious gap.

Two smaller decisions worth stating: percentiles are computed in Postgres over
**successful requests only**, because a refusal's latency is the time to refuse
and mixing those in would make a gateway that is denying everything look like the
fastest one you have ever run; and a tenant with no ceiling reports a **null**
quota fraction rather than 0%, because it is not "0% used", it is a tenant the
question does not apply to.

**There is still no ramp-load button**, which the plan sketched. Two things
justified leaving it out and only one of them has expired: shedding is built now,
and the page has a panel for it. The other stands — it would be a load-generating
endpoint inside a multi-tenant gateway, reachable by anything that can reach the
page. Drive load with `./loadtest/run_shed.sh` and watch it.

The shed panel prices shed traffic's tokens at the model they were shed away
from, and labels that column **counterfactual**: the other model would not have
produced the same token counts, so it indicates scale rather than money anybody
saved.

