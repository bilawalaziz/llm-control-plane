"""Per-tenant request-rate limit.

The third instrument, and the one whose whole value is in *where* it sits. A
quota bounds spend and a concurrency cap bounds the backend queue; both still
let a refused request walk the entire pre-dispatch pipeline before being told
no. The test that matters most here is therefore not "does it refuse" but
"does the refusal happen before anything expensive" -- see the admission test
below, which asserts against the quota counter rather than against a status
code.

Buckets live in Redis and outlive the test process, so every test clears its own
key on a tenant name nothing else uses. Without that the suite is green on a
clean Redis and refuses requests on its second run, which is the same failure the
cache fixture in conftest exists for.
"""

from __future__ import annotations

import asyncio

import pytest
from redis.asyncio import Redis

from llm_control_plane.ratelimit import RateLimiter, effective_burst

pytestmark = pytest.mark.asyncio

REDIS_URL = "redis://localhost:6380/0"


async def _clear(*tenants: str) -> None:
    redis = Redis.from_url(REDIS_URL, decode_responses=True)
    try:
        for tenant in tenants:
            await redis.delete(f"lcp:rate:{tenant}")
    finally:
        await redis.aclose()


# -- the bucket in isolation -------------------------------------------------


async def test_the_bucket_admits_a_burst_and_then_refuses():
    await _clear("unit-rate")
    redis = Redis.from_url(REDIS_URL, decode_responses=True)
    limiter = RateLimiter(redis)
    try:
        # An absent bucket starts full, so the first three go straight through.
        decisions = [await limiter.acquire("unit-rate", 1.0, 3) for _ in range(4)]
        assert [d.allowed for d in decisions] == [True, True, True, False]
        assert decisions[-1].retry_after_s > 0
    finally:
        await redis.delete(limiter.key("unit-rate"))
        await redis.aclose()


async def test_the_bucket_refills_at_the_configured_rate():
    """A refusal has to be temporary or it is an outage with a nicer name."""
    await _clear("unit-refill")
    redis = Redis.from_url(REDIS_URL, decode_responses=True)
    limiter = RateLimiter(redis)
    try:
        for _ in range(2):
            await limiter.acquire("unit-refill", 10.0, 2)
        assert (await limiter.acquire("unit-refill", 10.0, 2)).allowed is False
        await asyncio.sleep(0.25)      # 10/s means a token every 100 ms
        assert (await limiter.acquire("unit-refill", 10.0, 2)).allowed is True
    finally:
        await redis.delete(limiter.key("unit-refill"))
        await redis.aclose()


async def test_the_bucket_never_refills_past_its_burst():
    """Otherwise an idle tenant accumulates an unbounded allowance.

    A tenant quiet for an hour would come back able to send an hour's worth at
    once, which is precisely the burst the limit exists to bound.
    """
    await _clear("unit-cap")
    redis = Redis.from_url(REDIS_URL, decode_responses=True)
    limiter = RateLimiter(redis)
    try:
        await limiter.acquire("unit-cap", 100.0, 2)
        await asyncio.sleep(0.3)       # 100/s for 300 ms is 30 tokens' worth
        admitted = [await limiter.acquire("unit-cap", 100.0, 2) for _ in range(3)]
        assert [d.allowed for d in admitted] == [True, True, False]
    finally:
        await redis.delete(limiter.key("unit-cap"))
        await redis.aclose()


async def test_a_broken_limiter_fails_open():
    """Same direction as the concurrency limiter, opposite to the policy engine.

    Losing this should cost isolation, not availability: a tenant that has done
    nothing wrong must not be refused because Redis is unreachable.
    """
    unreachable = Redis.from_url("redis://127.0.0.1:1/0", decode_responses=True)
    decision = await RateLimiter(unreachable).acquire("unit", 1.0, 1)
    assert decision.allowed is True


async def test_no_configured_rate_does_not_touch_redis():
    """Unlimited is the default, and it has to be free as well as permissive."""
    unreachable = Redis.from_url("redis://127.0.0.1:1/0", decode_responses=True)
    limiter = RateLimiter(unreachable)
    assert (await limiter.acquire("unit", None)).allowed is True
    assert (await limiter.acquire("unit", 0)).allowed is True


async def test_burst_defaults_to_one_seconds_worth_and_never_to_zero():
    assert effective_burst(5.0, None) == 5
    assert effective_burst(5.0, 12) == 12
    # Below 1 req/s a derived burst of zero would refuse every request forever.
    assert effective_burst(0.2, None) == 1
