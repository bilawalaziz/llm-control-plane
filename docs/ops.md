# The ops view

A read-only dashboard, off by default because it shows every tenant's spend, and honest about a decision log that sheds rows under exactly the incidents somebody opens it to understand. Changing the rules is a separate surface behind a separate switch — see [admin.md](admin.md).

Part of the [llm-control-plane](../README.md) measurement write-up.

---

### The ops view

`/ops` is a single self-contained page polling `/ops/api/snapshot`: tenant spend
against quota, per-model p50/p95/p99, breaker state lights, decisions by outcome,
and the cache split by kind. No template engine, no static directory, nothing
fetched from a CDN — an ops page that goes blank when the network is unhappy is
backwards, since the network being unhappy is when you want to look at it.

**It had never worked in a browser.** The page fetched `"api/snapshot"`
*relative*, and `/ops` has no trailing slash, so a browser drops the last segment
and asks for `/api/snapshot` — not a route. Thirteen tests covered this surface
and every one was green, because they all requested `/ops/api/snapshot` directly.
An assertion that names a URL can only prove that route works; it cannot notice
the page asking for a different one. The check that covers it now reads the fetch
target *out of the served HTML*, resolves it the way a browser does, and requests
that.

### One tenant, in detail

Tenant names on the overview link to `/ops/t/{tenant}`, which polls
`/ops/api/tenant/{tenant}`: the limits actually enforced on each of that tenant's
credentials, its outcomes broken down by the `deny_*` vocabulary, its models, its
cache split, and a sparkline of request volume across the window.

**The limits shown are the enforced ones, not the configured ones.** A ceiling
can come from the principal's entitlement, from a policy rule, or from the
service default, and those disagree. The page resolves them through the same
`effective_rate_limit` and `effective_in_flight_limit` the request path uses, so
a tenant running under a service default does not read as unlimited. Policy
constraints are per `(subject, model)`, so a per-subject table has no single
value to show for them and does not pretend to.

**An unknown tenant is `known: false`, not a 404.** A tenant that sent nothing
and a tenant that does not exist render identically — every panel empty — so the
difference is carried in the payload and stated on the page. A status code cannot
say it, and it is the first thing an operator needs to know.

Every query behind the drill-down filters on `tenant_id` as well as `ts`, which
is the leading edge of `ix_decision_log_tenant_ts`. This is the page somebody
opens while an incident is happening, on the tenant with the most rows in it.

In-flight is read from Redis rather than from the process's own gauge, for the
reason `rules/measurement.md` gives about counters. `None` — no limiter
configured — and `0` render differently, because an unbounded tenant displayed as
zero reads as a quiet one.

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

