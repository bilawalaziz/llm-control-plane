"""Per-tenant spend quota, enforced before the upstream call.

Two decisions worth defending.

**Pre-flight, not post-hoc.** Debiting after the response has arrived means a
single large request can overshoot the ceiling by an unbounded amount -- you
only find out you were over budget once you already are. So the estimated
worst-case cost is *reserved* before the call and *settled* against real usage
afterwards.

**Redis with one Lua script, not an in-process counter.** An in-process counter
is correct for exactly one worker. The moment there are two, two requests can
both read "you have $0.01 left" and both proceed. Read-then-write over the
network is the same bug with extra steps. The check and the reserve therefore
happen inside a single Lua script, which Redis executes atomically, so no
interleaving is possible regardless of how many gateway workers exist.

The reservation is the *worst case*: estimated prompt tokens plus the capped
maximum output. Real usage is nearly always lower, so most settlements refund.
That asymmetry is deliberate -- the failure mode it avoids is admitting a
request you cannot afford.
"""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass

from redis.asyncio import Redis

log = logging.getLogger(__name__)

# Check and reserve in one atomic step.
#   KEYS[1] = quota counter key
#   ARGV[1] = limit in USD
#   ARGV[2] = amount to reserve in USD
#   ARGV[3] = key TTL in seconds
# Returns {allowed(0|1), used_after, limit}
RESERVE_LUA = """
local key    = KEYS[1]
local limit  = tonumber(ARGV[1])
local amount = tonumber(ARGV[2])
local ttl    = tonumber(ARGV[3])

local current = tonumber(redis.call('GET', key) or '0')

if (current + amount) > limit then
  return {0, tostring(current), tostring(limit)}
end

local updated = redis.call('INCRBYFLOAT', key, amount)
if redis.call('TTL', key) < 0 then
  redis.call('EXPIRE', key, ttl)
end
return {1, updated, tostring(limit)}
"""

# Settle a reservation against reality. Delta is usually negative (a refund).
#   KEYS[1] = quota counter key
#   ARGV[1] = signed delta in USD
#   ARGV[2] = key TTL in seconds
# Returns the counter after adjustment.
SETTLE_LUA = """
local key   = KEYS[1]
local delta = tonumber(ARGV[1])
local ttl   = tonumber(ARGV[2])

local updated = redis.call('INCRBYFLOAT', key, delta)
if tonumber(updated) < 0 then
  -- Refunds can only be caused by our own reservations, so a negative counter
  -- means bookkeeping drift (a crash between reserve and settle, a key that
  -- expired mid-request). Clamp rather than let it become free budget.
  redis.call('SET', key, '0')
  updated = '0'
end
if redis.call('TTL', key) < 0 then
  redis.call('EXPIRE', key, ttl)
end
return updated
"""


@dataclass(frozen=True)
class QuotaDecision:
    allowed: bool
    used_usd: float
    limit_usd: float
    reserved_usd: float
    window: str
    resets_at: dt.datetime

    @property
    def remaining_usd(self) -> float:
        return max(0.0, self.limit_usd - self.used_usd)

    def headers(self) -> dict[str, str]:
        """``X-RateLimit-*`` plus explicit quota headers.

        The conventional ``X-RateLimit-*`` triple is request-count shaped and
        this quota is denominated in dollars, so the units are spelled out in
        parallel headers rather than left for the client to guess.
        """
        reset_epoch = int(self.resets_at.timestamp())
        return {
            "X-RateLimit-Limit": f"{self.limit_usd:.6f}",
            "X-RateLimit-Remaining": f"{self.remaining_usd:.6f}",
            "X-RateLimit-Reset": str(reset_epoch),
            "X-RateLimit-Unit": "usd",
            "X-Quota-Window": self.window,
            "X-Quota-Limit-Usd": f"{self.limit_usd:.6f}",
            "X-Quota-Used-Usd": f"{self.used_usd:.6f}",
            "X-Quota-Remaining-Usd": f"{self.remaining_usd:.6f}",
        }


def window_for(now: dt.datetime | None = None) -> tuple[str, dt.datetime]:
    """Calendar-month window and the instant it resets."""
    now = now or dt.datetime.now(dt.UTC)
    label = f"{now.year:04d}-{now.month:02d}"
    if now.month == 12:
        reset = dt.datetime(now.year + 1, 1, 1, tzinfo=dt.UTC)
    else:
        reset = dt.datetime(now.year, now.month + 1, 1, tzinfo=dt.UTC)
    return label, reset


class QuotaLedger:
    """Atomic check-and-reserve, and settlement, against Redis."""

    def __init__(self, redis: Redis, key_prefix: str = "lcp:quota") -> None:
        self.redis = redis
        self.key_prefix = key_prefix
        self._reserve = redis.register_script(RESERVE_LUA)
        self._settle = redis.register_script(SETTLE_LUA)

    def key(self, tenant_id: str, window: str) -> str:
        return f"{self.key_prefix}:{tenant_id}:{window}"

    async def reserve(
        self,
        tenant_id: str,
        limit_usd: float,
        amount_usd: float,
        *,
        now: dt.datetime | None = None,
    ) -> QuotaDecision:
        window, resets_at = window_for(now)
        key = self.key(tenant_id, window)
        # Two windows of slack on the TTL so a request in flight across a
        # month boundary cannot settle against a key that has just vanished.
        ttl = max(int((resets_at - (now or dt.datetime.now(dt.UTC))).total_seconds()), 60) + 86400
        allowed, used, limit = await self._reserve(keys=[key], args=[limit_usd, amount_usd, ttl])
        return QuotaDecision(
            allowed=bool(int(allowed)),
            used_usd=float(used),
            limit_usd=float(limit),
            reserved_usd=amount_usd if int(allowed) else 0.0,
            window=window,
            resets_at=resets_at,
        )

    async def settle(
        self, tenant_id: str, delta_usd: float, *, now: dt.datetime | None = None
    ) -> float:
        """Apply the difference between what was reserved and what was spent."""
        window, resets_at = window_for(now)
        key = self.key(tenant_id, window)
        ttl = max(int((resets_at - (now or dt.datetime.now(dt.UTC))).total_seconds()), 60) + 86400
        updated = await self._settle(keys=[key], args=[delta_usd, ttl])
        return float(updated)

    async def peek(self, tenant_id: str, *, now: dt.datetime | None = None) -> float:
        window, _ = window_for(now)
        raw = await self.redis.get(self.key(tenant_id, window))
        return float(raw) if raw else 0.0
