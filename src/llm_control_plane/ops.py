"""Read models for the ops view.

Everything here is a **read over the decision log**, aggregated in Postgres over
a bounded window. Nothing in this module touches the request path, and nothing
in the request path waits on it: an ops surface that can slow down serving is a
liability dressed as visibility.

Two things shape the whole file.

**The decision log is not a complete record and this must not pretend it is.**
The writer sheds rows when it cannot keep up -- 46,010 of 104,176 in one
noisy-neighbour arm, 44% -- and it is exactly the interesting moments, the
rejection storms, where it sheds most. So every response carries the drop count
alongside the numbers, and the page says so. A dashboard that renders a partial
sample as a total is worse than no dashboard, because it produces confident
wrong conclusions instead of an obvious gap.

**Percentiles come from Postgres, not from Python.** ``percentile_cont`` over an
indexed window is one query; pulling rows out to sort them here would move
megabytes for a number the database can compute in place, and would get slower
exactly as traffic grows.
"""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import asdict, dataclass, field

from sqlalchemy import text

from .cost import usd_cost
from .db import Database

log = logging.getLogger(__name__)

# Bounded on purpose. "All time" over a table that grows forever is a query
# whose cost is unbounded and whose answer is dominated by history nobody is
# looking at. The window is a parameter so an operator can widen it knowingly.
DEFAULT_WINDOW_MINUTES = 15


@dataclass
class TenantRow:
    tenant_id: str
    requests: int
    spend_usd: float
    quota_usd: float | None
    denials: int
    cache_hits: int

    @property
    def quota_used_fraction(self) -> float | None:
        """None rather than 0 when there is no quota to be a fraction of.

        A tenant with no configured ceiling is not "0% used"; it is a tenant the
        question does not apply to, and rendering it as an empty bar would read
        as plenty of headroom.
        """
        if not self.quota_usd:
            return None
        return self.spend_usd / self.quota_usd


@dataclass
class ModelRow:
    model: str
    requests: int
    p50_ms: float | None
    p95_ms: float | None
    p99_ms: float | None
    spend_usd: float


@dataclass
class BreakerRow:
    backend: str
    state: str
    failures: int
    # Whether this backend's traffic is currently being diverted to a cheaper
    # one. It sits next to the breaker state because they are the two ways a
    # backend can be taken out of its normal rotation, and an operator looking at
    # a quiet backend needs to know which of them is responsible. Read from the
    # live controller, like the state above and for the same reason.
    shedding: bool = False


@dataclass
class ShedRow:
    """One substitution the gateway made, aggregated over the window."""

    from_model: str
    to_model: str
    reason: str
    requests: int
    # What these requests cost at the model that answered, and what the same
    # token counts would have cost at the model they were shed away from. The
    # second is counterfactual and labelled as such on the page: the expensive
    # model would not have produced the same token counts, so this is an
    # indication of scale, not a saving anybody banked.
    spend_usd: float
    would_have_cost_usd: float


@dataclass
class Snapshot:
    """One poll's worth of everything the page draws."""

    window_minutes: int
    generated_at: str
    tenants: list[TenantRow] = field(default_factory=list)
    models: list[ModelRow] = field(default_factory=list)
    breakers: list[BreakerRow] = field(default_factory=list)
    decisions: dict[str, int] = field(default_factory=dict)
    cache: dict[str, int] = field(default_factory=dict)
    shed: list[ShedRow] = field(default_factory=list)
    # Rows the writer could not persist, for the whole process lifetime rather
    # than the window -- the counter is cumulative and there is no honest way to
    # attribute drops to a time bucket they were never written into.
    dropped_rows: int = 0
    # True when this snapshot is known to be built on an incomplete sample.
    partial: bool = False

    def to_dict(self) -> dict:
        return {
            "window_minutes": self.window_minutes,
            "generated_at": self.generated_at,
            "tenants": [
                {**asdict(row), "quota_used_fraction": row.quota_used_fraction}
                for row in self.tenants
            ],
            "models": [asdict(row) for row in self.models],
            "breakers": [asdict(row) for row in self.breakers],
            "decisions": self.decisions,
            "cache": self.cache,
            "shed": [asdict(row) for row in self.shed],
            "dropped_rows": self.dropped_rows,
            "partial": self.partial,
        }


TENANT_SQL = """
SELECT tenant_id,
       count(*)                                        AS requests,
       coalesce(sum(usd_cost), 0)                      AS spend_usd,
       count(*) FILTER (WHERE decision LIKE 'deny%')   AS denials,
       count(*) FILTER (WHERE cache_hit)               AS cache_hits
FROM decision_log
WHERE ts >= :since
GROUP BY tenant_id
ORDER BY spend_usd DESC
"""

# Latency percentiles per model, over successful requests only. A refused
# request's latency is the time to refuse -- microseconds -- and letting those
# into the same distribution would make a gateway that is denying everything
# look like the fastest one you have ever run.
MODEL_SQL = """
SELECT model,
       count(*)                                                   AS requests,
       percentile_cont(0.50) WITHIN GROUP (ORDER BY latency_ms)   AS p50_ms,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms)   AS p95_ms,
       percentile_cont(0.99) WITHIN GROUP (ORDER BY latency_ms)   AS p99_ms,
       coalesce(sum(usd_cost), 0)                                 AS spend_usd
FROM decision_log
WHERE ts >= :since AND decision IN ('allow', 'cache_hit') AND model <> ''
GROUP BY model
ORDER BY requests DESC
"""

DECISION_SQL = """
SELECT decision, count(*) AS n
FROM decision_log
WHERE ts >= :since
GROUP BY decision
ORDER BY n DESC
"""

# Split by kind rather than by the cache_hit boolean. An exact hit and a
# semantic hit are different promises -- one returns the answer to this request,
# the other returns one something judged equivalent -- and an operator watching
# for a bad answer needs to see which population is growing.
CACHE_SQL = """
SELECT coalesce(cache_kind, 'miss') AS kind, count(*) AS n
FROM decision_log
WHERE ts >= :since
GROUP BY kind
"""

# Substitutions, and the tokens they involved. The counterfactual cost is
# computed in Python from these sums rather than in SQL, because the rate card
# lives in cost.py and duplicating it into a CASE expression would create a
# second copy of the prices that nothing keeps in step with the first.
SHED_SQL = """
SELECT shed_from,
       model                       AS to_model,
       shed_reason,
       count(*)                    AS requests,
       coalesce(sum(tokens_in), 0) AS tokens_in,
       coalesce(sum(tokens_out), 0) AS tokens_out
FROM decision_log
WHERE ts >= :since AND shed_from IS NOT NULL
GROUP BY shed_from, model, shed_reason
ORDER BY requests DESC
"""


class OpsReader:
    """Aggregations for the dashboard. Owns no state beyond its engine."""

    def __init__(self, database: Database) -> None:
        self.db = database

    async def snapshot(
        self,
        *,
        window_minutes: int = DEFAULT_WINDOW_MINUTES,
        quotas: dict[str, float] | None = None,
        breakers: list[BreakerRow] | None = None,
        dropped_rows: int = 0,
    ) -> Snapshot:
        """One poll. Quotas and breaker states are passed in, not queried.

        Both live in the running process -- entitlements come from the principal
        store or the policy engine, breaker state from the objects making the
        decisions. Reading either from the database would be reporting what was
        true when a row was written rather than what is true now, which for a
        breaker light is the difference between an alarm and a souvenir.
        """
        since = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=window_minutes)
        snapshot = Snapshot(
            window_minutes=window_minutes,
            generated_at=dt.datetime.now(dt.UTC).isoformat(),
            breakers=breakers or [],
            dropped_rows=dropped_rows,
            partial=dropped_rows > 0,
        )

        rows = await self._fetch(TENANT_SQL, since)
        quotas = quotas or {}
        snapshot.tenants = [
            TenantRow(
                tenant_id=row["tenant_id"],
                requests=int(row["requests"]),
                spend_usd=float(row["spend_usd"]),
                quota_usd=quotas.get(row["tenant_id"]),
                denials=int(row["denials"]),
                cache_hits=int(row["cache_hits"]),
            )
            for row in rows
        ]

        snapshot.models = [
            ModelRow(
                model=row["model"],
                requests=int(row["requests"]),
                p50_ms=_as_float(row["p50_ms"]),
                p95_ms=_as_float(row["p95_ms"]),
                p99_ms=_as_float(row["p99_ms"]),
                spend_usd=float(row["spend_usd"]),
            )
            for row in await self._fetch(MODEL_SQL, since)
        ]

        snapshot.decisions = {
            row["decision"]: int(row["n"]) for row in await self._fetch(DECISION_SQL, since)
        }
        snapshot.cache = {
            row["kind"]: int(row["n"]) for row in await self._fetch(CACHE_SQL, since)
        }
        snapshot.shed = [
            ShedRow(
                from_model=row["shed_from"],
                to_model=row["to_model"],
                reason=row["shed_reason"] or "unknown",
                requests=int(row["requests"]),
                spend_usd=usd_cost(
                    row["to_model"], int(row["tokens_in"]), int(row["tokens_out"])
                ),
                would_have_cost_usd=usd_cost(
                    row["shed_from"], int(row["tokens_in"]), int(row["tokens_out"])
                ),
            )
            for row in await self._fetch(SHED_SQL, since)
        ]
        return snapshot

    async def _fetch(self, sql: str, since: dt.datetime) -> list[dict]:
        """Run one aggregation. A failure here returns nothing, never raises.

        The dashboard is an observability surface; if it cannot read, the honest
        answer is an empty panel. Propagating would turn a reporting problem into
        an HTTP 500 that looks like the gateway itself is unhealthy.
        """
        engine = self.db.engine
        if engine is None:
            return []
        try:
            async with engine.connect() as conn:
                result = await conn.execute(text(sql), {"since": since})
                return [dict(row._mapping) for row in result]
        except Exception:
            log.warning("ops query failed; returning an empty panel", exc_info=True)
            return []


def _as_float(value) -> float | None:
    return None if value is None else float(value)
