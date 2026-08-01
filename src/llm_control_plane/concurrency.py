"""Per-tenant in-flight concurrency cap.

The noisy-neighbour campaign measured what the absence of this costs: a
neighbour's burst took the victim tenant's p95 from 956 ms to 6314 ms, and the
victim lost 66% of its throughput on top. The only isolation this gateway had was
the monthly spend ceiling, and **a spend ceiling and a concurrency ceiling are
different instruments**. The first bounds what a tenant can cost. Only the second
bounds how much of a shared backend's queue it can occupy at one instant, and
queue occupancy is what a neighbour actually feels.

Counted in Redis rather than in-process for the same reason ``quota.py`` is: an
in-process counter is correct for exactly one worker, and would produce a fix
that measures beautifully against the single-worker load test and silently stops
working the moment the gateway is scaled.

**A slot that is never released is the failure that matters.** A crash between
acquire and release would permanently consume capacity that nothing can recover,
and the tenant would degrade until a human noticed. Every counter therefore
carries a TTL, and the release is written to be safe to call twice.

**The TTL is a weaker backstop than it looks, and the reason is worth stating.**
It is refreshed on every acquire, so it expires only after a tenant has been
*entirely* idle for its duration. A tenant sending steady traffic refreshes its
own leak indefinitely: each leaked slot is permanent, they accumulate, and the
tenant converges on sitting at its ceiling forever. That is the busy tenant --
the one with enough traffic for the leak to happen at all. Draining is therefore
real but only for the abandoned-and-then-quiet case, and it is not a substitute
for releasing the slot. See ``GatewayService.schedule_release_slot`` for the
path where that nearly went wrong.
"""

from __future__ import annotations

import logging

from redis.asyncio import Redis

from .metrics import CONCURRENCY_IN_FLIGHT, CONCURRENCY_REJECTIONS

log = logging.getLogger(__name__)


# Check and increment in one round trip. Two calls (GET then INCR) race exactly
# where it matters: under the burst this exists to contain, every caller reads
# the same under-limit value and every one of them then increments.
ACQUIRE_LUA = """
local key   = KEYS[1]
local limit = tonumber(ARGV[1])
local ttl   = tonumber(ARGV[2])

local current = tonumber(redis.call('GET', key) or '0')
if current >= limit then
  return {0, current}
end

local updated = redis.call('INCR', key)
-- Refreshed on every acquire, so a busy tenant's counter never expires under it
-- while an abandoned one drains on its own.
redis.call('EXPIRE', key, ttl)
return {1, updated}
"""

# Clamped at zero. A release without a matching acquire -- a double release, or
# one that outlived its counter's TTL -- would otherwise drive the counter
# negative and hand the tenant unlimited capacity, turning a safety mechanism
# into the opposite.
RELEASE_LUA = """
local key = KEYS[1]
local current = tonumber(redis.call('GET', key) or '0')
if current <= 0 then
  return 0
end
return redis.call('DECR', key)
"""


class ConcurrencyLimiter:
    """One in-flight counter per tenant."""

    def __init__(
        self, redis: Redis, *, key_prefix: str = "lcp:inflight", ttl_seconds: int = 300
    ) -> None:
        self.redis = redis
        self.key_prefix = key_prefix
        # Long enough to outlive the slowest legitimate request (upstream
        # timeout is 120s) and short enough that a leaked slot is measured in
        # minutes rather than forever.
        self.ttl = ttl_seconds
        self._acquire = redis.register_script(ACQUIRE_LUA)
        self._release = redis.register_script(RELEASE_LUA)

    def key(self, tenant_id: str) -> str:
        return f"{self.key_prefix}:{tenant_id}"

    async def acquire(self, tenant_id: str, limit: int | None) -> bool:
        """Take a slot. False means the tenant is at its ceiling.

        A Redis failure returns True — fail **open**. This is the opposite of the
        policy engine, which fails closed, and the difference is deliberate: a
        policy failure that admits a request grants access nobody was entitled
        to, while a limiter failure that refuses one denies service to a tenant
        who has done nothing wrong. Losing the limiter should cost isolation, not
        availability.
        """
        if not limit or limit <= 0:
            return True
        try:
            allowed, current = await self._acquire(
                keys=[self.key(tenant_id)], args=[limit, self.ttl]
            )
        except Exception:
            log.warning("concurrency limiter unavailable; failing open", exc_info=True)
            return True
        CONCURRENCY_IN_FLIGHT.labels(tenant=tenant_id).set(float(current))
        if not int(allowed):
            CONCURRENCY_REJECTIONS.labels(tenant=tenant_id).inc()
            return False
        return True

    async def release(self, tenant_id: str, limit: int | None) -> None:
        """Give the slot back. Never raises; the TTL is the backstop."""
        if not limit or limit <= 0:
            return
        try:
            current = await self._release(keys=[self.key(tenant_id)])
        except Exception:
            log.warning("concurrency slot release failed; it will expire", exc_info=True)
            return
        CONCURRENCY_IN_FLIGHT.labels(tenant=tenant_id).set(float(current))

    async def peek(self, tenant_id: str) -> int:
        raw = await self.redis.get(self.key(tenant_id))
        return int(raw) if raw else 0
