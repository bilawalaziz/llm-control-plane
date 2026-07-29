"""Per-tenant request-rate limit -- the third instrument.

Three limits, three different questions, and they are not substitutes.
``quota.py`` bounds **what a tenant costs**. ``concurrency.py`` bounds **how
much of the backend's queue it holds at one instant**. Neither bounds **how
often it may knock on the door**, and the noisy-neighbour campaign measured what
that omission costs: a working concurrency cap turns a burst into a *rejection
storm* -- 103,464 attempts in 120 s, of which 322 reached a backend -- and every
one of those refusals still paid a JWT verification, a policy pass, a cache
lookup and two Redis round trips before being told no. Admission's own mean cost
rose from 2.00 ms to 3.69 ms under it.

**A token bucket, not a sliding-window log.** The exact way to count requests in
a window is a sorted set with one member per request, and under the load this
exists to contain that is ~100k members per tenant per two minutes: the limiter
would allocate in proportion to the storm it is refusing, which is the wrong
direction for a component whose entire purpose is to make being shouted at
cheap. A bucket is two numbers regardless of the offered rate.

**Not a fixed window either.** A counter that resets on a wall-clock boundary
admits the full allowance on each side of it, so a tenant limited to N/s can
land 2N inside one second by straddling the edge -- and it will, because the
burst is not politely distributed.

**Time comes from Redis, not from the gateway.** ``TIME`` is read inside the
script, so the refill arithmetic does not depend on several gateway workers
agreeing about the clock. Passing the caller's timestamp in would make a skewed
worker's bucket refill faster than everyone else's.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass

from redis.asyncio import Redis

from .metrics import RATE_LIMIT_REJECTIONS

log = logging.getLogger(__name__)


# Refill-on-read: the bucket stores a level and the instant it was last touched,
# and every call credits the tokens that accrued in between. Nothing runs on a
# timer, so an idle tenant costs nothing until it returns.
#
#   KEYS[1] = bucket key
#   ARGV[1] = sustained rate, tokens per second
#   ARGV[2] = burst, the bucket's capacity in tokens
#   ARGV[3] = key TTL in seconds
# Returns {allowed(0|1), tokens_remaining, retry_after_seconds}
ACQUIRE_LUA = """
local key   = KEYS[1]
local rate  = tonumber(ARGV[1])
local burst = tonumber(ARGV[2])
local ttl   = tonumber(ARGV[3])

local now_pair = redis.call('TIME')
local now = tonumber(now_pair[1]) + (tonumber(now_pair[2]) / 1000000)

local state = redis.call('HMGET', key, 'tokens', 'ts')
-- An absent bucket starts full. Starting it empty would throttle a tenant's
-- very first request, which is indistinguishable to them from an outage.
local tokens = tonumber(state[1])
local last   = tonumber(state[2])
if tokens == nil or last == nil then
  tokens = burst
  last = now
end

-- Clamped at zero: a clock that moved backwards must not mint tokens.
local elapsed = now - last
if elapsed < 0 then elapsed = 0 end
tokens = math.min(burst, tokens + (elapsed * rate))

local allowed = 0
local retry = 0
if tokens >= 1 then
  tokens = tokens - 1
  allowed = 1
else
  -- How long until the next whole token. This is the honest Retry-After: it is
  -- derived from the bucket rather than being a constant that happens to look
  -- reasonable.
  retry = (1 - tokens) / rate
end

redis.call('HSET', key, 'tokens', tokens, 'ts', now)
-- Refreshed on every call, so a busy tenant's bucket never expires under it
-- while an idle one disappears instead of leaving a key per tenant forever.
redis.call('EXPIRE', key, ttl)
return {allowed, tostring(tokens), tostring(retry)}
"""


@dataclass(frozen=True)
class RateDecision:
    """The bucket's answer, and enough of its state to tell the caller where it stands."""

    allowed: bool
    tokens_remaining: float
    retry_after_s: float
    rate: float
    burst: int

    def headers(self) -> dict[str, str]:
        """Request-denominated limit headers.

        Deliberately **not** the conventional ``X-RateLimit-Limit/Remaining/
        Reset`` triple: ``quota.py`` already emits those, denominated in USD and
        marked ``X-RateLimit-Unit: usd``. Two limits can refuse the same caller,
        and a header whose units depend on which one got there first is worse to
        integrate against than a longer name. The dollar limit keeps the short
        names it has published; the request limit spells itself out.

        An unlimited tenant gets nothing rather than a limit of zero, which
        reads to a client as "you may send no requests" — the opposite of what
        it means here.
        """
        if self.rate <= 0:
            return {}
        headers = {
            "X-RateLimit-Requests-Limit": f"{self.rate:g}",
            "X-RateLimit-Requests-Burst": str(self.burst),
            "X-RateLimit-Requests-Remaining": f"{max(0.0, self.tokens_remaining):.3f}",
            "X-RateLimit-Requests-Unit": "requests-per-second",
        }
        if not self.allowed:
            # Whole seconds, never zero: a Retry-After of 0 invites an immediate
            # retry, which is the behaviour this exists to stop.
            headers["Retry-After"] = str(max(1, math.ceil(self.retry_after_s)))
        return headers


class RateLimiter:
    """One token bucket per tenant."""

    def __init__(
        self, redis: Redis, *, key_prefix: str = "lcp:rate", ttl_seconds: int = 300
    ) -> None:
        self.redis = redis
        self.key_prefix = key_prefix
        # Only has to outlive the time it takes a bucket to refill completely;
        # past that point an absent key and a full bucket are the same thing.
        self.ttl = ttl_seconds
        self._acquire = redis.register_script(ACQUIRE_LUA)

    def key(self, tenant_id: str) -> str:
        return f"{self.key_prefix}:{tenant_id}"

    async def acquire(
        self, tenant_id: str, rate: float | None, burst: int | None = None
    ) -> RateDecision:
        """Spend one token, or refuse.

        A Redis failure admits the request -- fail **open**, matching
        ``concurrency.py`` and opposite to the policy engine. A policy failure
        that admits grants access nobody was entitled to; a limiter failure that
        refuses denies service to a tenant who has done nothing wrong. Losing
        the limiter should cost isolation, not availability.

        There is nothing to release. A token is *spent*, not held, so unlike an
        in-flight slot there is no terminal path that owes anything back and no
        way to leak capacity by ending the request in an unexpected place.
        """
        if not rate or rate <= 0:
            return RateDecision(True, 0.0, 0.0, 0.0, 0)
        capacity = effective_burst(rate, burst)
        try:
            allowed, tokens, retry = await self._acquire(
                keys=[self.key(tenant_id)], args=[rate, capacity, self.ttl]
            )
        except Exception:
            log.warning("rate limiter unavailable; failing open", exc_info=True)
            return RateDecision(True, 0.0, 0.0, rate, capacity)
        decision = RateDecision(
            allowed=bool(int(allowed)),
            tokens_remaining=float(tokens),
            retry_after_s=float(retry),
            rate=rate,
            burst=capacity,
        )
        if not decision.allowed:
            RATE_LIMIT_REJECTIONS.labels(tenant=tenant_id).inc()
        return decision

    async def peek(self, tenant_id: str) -> float | None:
        """Current token level, or None if the tenant has no bucket yet."""
        raw = await self.redis.hget(self.key(tenant_id), "tokens")
        return float(raw) if raw is not None else None


def effective_burst(rate: float, burst: int | None) -> int:
    """Bucket capacity, defaulting to one second's worth of the sustained rate.

    A bucket with no burst above the rate is not a rate limit, it is a metronome:
    two requests arriving in the same millisecond would refuse one of them even
    from a tenant well inside its allowance. At least one token, always, or a
    tenant configured below 1 req/s could never send anything.
    """
    if burst and burst > 0:
        return burst
    return max(1, math.ceil(rate))
