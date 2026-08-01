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
import os

import pytest
from redis.asyncio import Redis

from llm_control_plane.config import Settings
from llm_control_plane.principals import Principal, PrincipalStore
from llm_control_plane.ratelimit import RateLimiter, effective_burst

from .conftest import TEST_DATABASE_URL, make_gateway, spec_for
from .stub_backend import StubBackend

pytestmark = pytest.mark.asyncio

REDIS_URL = "redis://localhost:6380/0"


async def _clear(*tenants: str) -> None:
    redis = Redis.from_url(REDIS_URL, decode_responses=True)
    try:
        for tenant in tenants:
            await redis.delete(f"lcp:rate:{tenant}")
    finally:
        await redis.aclose()


def _principals(rate: float | None, burst: int | None = None, **kwargs) -> PrincipalStore:
    return PrincipalStore(
        {
            "t": Principal(
                subject="t",
                tenant_id="rated",
                monthly_usd_quota=1000.0,
                allowed_models=("stub-model", "llama3.2:1b"),
                requests_per_second=rate,
                rate_burst=burst,
                **kwargs,
            )
        }
    )


def _settings(**kwargs) -> Settings:
    base = {
        "database_url": TEST_DATABASE_URL,
        "enabled_backends": "cheap",
        "auth_required": True,
        "redis_url": REDIS_URL,
    }
    base.update(kwargs)
    return Settings(**base)


def _body(model: str = "stub-model") -> dict:
    return {"model": model, "messages": [{"role": "user", "content": "hi"}]}


async def _quota_used(tenant: str) -> float:
    """The tenant's reserved spend, read on the test's own event loop.

    The gateway's Redis client belongs to the server thread's loop; touching it
    from here is a different-loop error rather than a real assertion.
    """
    import datetime as dt

    now = dt.datetime.now(dt.UTC)
    redis = Redis.from_url(REDIS_URL, decode_responses=True)
    try:
        raw = await redis.get(f"lcp:quota:{tenant}:{now.year:04d}-{now.month:02d}")
        return float(raw) if raw else 0.0
    finally:
        await redis.aclose()


async def _clear_quota(tenant: str) -> None:
    import datetime as dt

    now = dt.datetime.now(dt.UTC)
    redis = Redis.from_url(REDIS_URL, decode_responses=True)
    try:
        await redis.delete(f"lcp:quota:{tenant}:{now.year:04d}-{now.month:02d}")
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
        await asyncio.sleep(0.25)  # 10/s means a token every 100 ms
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
        await asyncio.sleep(0.3)  # 100/s for 300 ms is 30 tokens' worth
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


# -- through the gateway -----------------------------------------------------


async def test_a_tenant_over_its_rate_is_refused_and_told_when_to_return(stub: StubBackend):
    await _clear("rated")
    spec = spec_for(stub, "only", model="stub-model")
    settings = _settings()
    from llm_control_plane.auth import issue_token

    async for client, _ in make_gateway(settings, [spec], principals=_principals(1.0, 2)):
        token = issue_token(settings, "t", tenant_id="rated")
        headers = {"authorization": f"Bearer {token}"}
        codes = []
        for _ in range(4):
            response = await client.post("/v1/chat/completions", json=_body(), headers=headers)
            codes.append(response.status_code)
        assert codes[:2] == [200, 200], f"the burst should pass: {codes}"
        assert 429 in codes[2:], f"the rate should bite after the burst: {codes}"

        refused = await client.post("/v1/chat/completions", json=_body(), headers=headers)
        assert refused.status_code == 429
        assert refused.headers["x-ratelimit-requests-limit"] == "1"
        assert refused.headers["x-ratelimit-requests-burst"] == "2"
        # Derived from the bucket, and never zero -- a Retry-After of 0 invites
        # the immediate retry this exists to stop.
        assert int(refused.headers["retry-after"]) >= 1
    await _clear("rated")


async def test_the_refusal_happens_before_anything_expensive(stub: StubBackend):
    """The claim the whole placement rests on.

    A rate limit that sits after admission bounds the backend a second time and
    the gateway not at all. So this asserts against the *quota counter*: a
    rate-refused request must not have reserved spend, which means it never
    reached admission, which means it never paid for policy or the cache lookup
    either.
    """
    await _clear("rated")
    await _clear_quota("rated")
    # A priced model, so a reservation would be visible if one happened.
    spec = spec_for(stub, "only", model="llama3.2:1b")
    settings = _settings()
    from llm_control_plane.auth import issue_token

    async for client, _ in make_gateway(settings, [spec], principals=_principals(0.5, 1)):
        token = issue_token(settings, "t", tenant_id="rated")
        headers = {"authorization": f"Bearer {token}"}
        first = await client.post(
            "/v1/chat/completions", json=_body("llama3.2:1b"), headers=headers
        )
        assert first.status_code == 200
        await client.get("/healthz")  # let the settlement worker land
        after_one = await _quota_used("rated")

        calls_before = stub.call_count
        for _ in range(5):
            response = await client.post(
                "/v1/chat/completions", json=_body("llama3.2:1b"), headers=headers
            )
            assert response.status_code == 429

        assert stub.call_count == calls_before, "a refused request reached the backend"
        assert await _quota_used("rated") == after_one, (
            "a rate-refused request reserved quota, so it reached admission"
        )
    await _clear("rated")
    await _clear_quota("rated")


async def test_a_refusal_is_logged_as_deny_rate(stub: StubBackend, db_reader):
    """Its own word in the decision log, not 'error' and not 'deny_quota'.

    Three limits can answer 429 and they are answered differently: this one
    clears in the time a token refills, capacity clears when a request finishes,
    quota clears at month end. Collapsing them loses the only distinction the
    log exists to preserve.
    """
    await _clear("rated")
    spec = spec_for(stub, "only", model="stub-model")
    settings = _settings()
    from llm_control_plane.auth import issue_token

    async for client, _ in make_gateway(settings, [spec], principals=_principals(0.5, 1)):
        token = issue_token(settings, "t", tenant_id="rated")
        headers = {"authorization": f"Bearer {token}"}
        await client.post("/v1/chat/completions", json=_body(), headers=headers)

        trace = "rate-decision-" + os.urandom(6).hex()
        refused = await client.post(
            "/v1/chat/completions",
            json=_body(),
            headers={**headers, "x-trace-id": trace},
        )
        assert refused.status_code == 429

        rows = await db_reader(trace)
        assert [r["decision"] for r in rows] == ["deny_rate"]
        assert rows[0]["status_code"] == 429
        assert rows[0]["tenant_id"] == "rated"
    await _clear("rated")


async def test_an_admitted_request_is_told_where_it_stands(stub: StubBackend):
    """Not only the caller being refused -- the same reason quota emits headers
    on every response. A client that only learns its budget by exceeding it
    cannot pace itself."""
    await _clear("rated")
    spec = spec_for(stub, "only", model="stub-model")
    settings = _settings()
    from llm_control_plane.auth import issue_token

    async for client, _ in make_gateway(settings, [spec], principals=_principals(4.0, 4)):
        token = issue_token(settings, "t", tenant_id="rated")
        response = await client.post(
            "/v1/chat/completions",
            json=_body(),
            headers={"authorization": f"Bearer {token}"},
        )
        assert response.status_code == 200
        assert float(response.headers["x-ratelimit-requests-remaining"]) < 4.0
        # The dollar-denominated triple is untouched and still means dollars.
        assert response.headers["x-ratelimit-unit"] == "usd"
        assert "retry-after" not in response.headers
    await _clear("rated")


async def test_no_configured_rate_leaves_every_caller_unlimited(stub: StubBackend):
    """Unlimited stays the default, so this cannot silently throttle anyone.

    And an unlimited tenant is told nothing rather than told its limit is zero,
    which a client would read as 'send nothing'.
    """
    await _clear("rated")
    spec = spec_for(stub, "only", model="stub-model")
    settings = _settings()
    from llm_control_plane.auth import issue_token

    async for client, _ in make_gateway(settings, [spec], principals=_principals(None)):
        token = issue_token(settings, "t", tenant_id="rated")
        headers = {"authorization": f"Bearer {token}"}
        responses = await asyncio.gather(
            *[client.post("/v1/chat/completions", json=_body(), headers=headers) for _ in range(8)]
        )
        assert [r.status_code for r in responses] == [200] * 8
        assert "x-ratelimit-requests-limit" not in responses[0].headers
    await _clear("rated")


async def test_the_service_default_applies_to_a_principal_without_its_own(stub: StubBackend):
    """The entitlement overrides the default; the default covers everyone else."""
    await _clear("rated")
    spec = spec_for(stub, "only", model="stub-model")
    settings = _settings(default_requests_per_second=1.0, default_rate_burst=1)
    from llm_control_plane.auth import issue_token

    async for client, _ in make_gateway(settings, [spec], principals=_principals(None)):
        token = issue_token(settings, "t", tenant_id="rated")
        headers = {"authorization": f"Bearer {token}"}
        first = await client.post("/v1/chat/completions", json=_body(), headers=headers)
        second = await client.post("/v1/chat/completions", json=_body(), headers=headers)
        assert first.status_code == 200
        assert second.status_code == 429
    await _clear("rated")
