"""Per-tenant in-flight concurrency cap.

The instrument the noisy-neighbour campaign showed was missing. A spend ceiling
bounds what a tenant costs; only this bounds how much of a shared backend's
queue it holds at once, which is what a neighbour actually feels.

The tests that matter here are the ones about *releasing*. A cap that admits
correctly and leaks slots degrades a tenant to nothing over time, and does it
silently — the tenant simply gets slower until someone looks.
"""

from __future__ import annotations

import asyncio
import os

import pytest
from redis.asyncio import Redis

from llm_control_plane.concurrency import ConcurrencyLimiter
from llm_control_plane.config import Settings
from llm_control_plane.principals import Principal, PrincipalStore

from .conftest import TEST_DATABASE_URL, make_gateway, spec_for
from .stub_backend import StubBackend

pytestmark = pytest.mark.asyncio

REDIS_URL = "redis://localhost:6380/0"


def _principals(limit: int | None) -> PrincipalStore:
    return PrincipalStore(
        {
            "t": Principal(
                subject="t",
                tenant_id="capped",
                monthly_usd_quota=1000.0,
                allowed_models=("stub-model",),
                max_in_flight=limit,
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


def _body() -> dict:
    return {"model": "stub-model", "messages": [{"role": "user", "content": "hi"}]}


async def _peek(tenant: str) -> int:
    """Read the counter on the test's own loop.

    The gateway's Redis client belongs to the server thread's loop; touching it
    from here is a different-loop error rather than a real assertion.
    """
    redis = Redis.from_url(REDIS_URL, decode_responses=True)
    try:
        raw = await redis.get(f"lcp:inflight:{tenant}")
        return int(raw) if raw else 0
    finally:
        await redis.aclose()


async def _clear(tenant: str = "capped") -> None:
    redis = Redis.from_url(REDIS_URL, decode_responses=True)
    try:
        await redis.delete(f"lcp:inflight:{tenant}")
    finally:
        await redis.aclose()


# -- the limiter in isolation ------------------------------------------------


async def test_the_counter_admits_up_to_the_limit_and_then_refuses():
    await _clear("unit")
    redis = Redis.from_url(REDIS_URL, decode_responses=True)
    limiter = ConcurrencyLimiter(redis)
    try:
        assert [await limiter.acquire("unit", 2) for _ in range(3)] == [True, True, False]
        await limiter.release("unit", 2)
        assert await limiter.acquire("unit", 2) is True
    finally:
        await redis.delete(limiter.key("unit"))
        await redis.aclose()


async def test_a_release_without_an_acquire_cannot_create_capacity():
    """A double release, or one that outlived its counter's TTL.

    Without the clamp the counter goes negative and the tenant gets *unlimited*
    capacity — a safety mechanism turned into its opposite, and silently.
    """
    await _clear("unit")
    redis = Redis.from_url(REDIS_URL, decode_responses=True)
    limiter = ConcurrencyLimiter(redis)
    try:
        for _ in range(5):
            await limiter.release("unit", 2)
        assert await limiter.peek("unit") == 0
        assert [await limiter.acquire("unit", 2) for _ in range(3)] == [True, True, False]
    finally:
        await redis.delete(limiter.key("unit"))
        await redis.aclose()


async def test_a_broken_limiter_fails_open():
    """Opposite of the policy engine, deliberately.

    A policy failure that admits grants access nobody was entitled to. A limiter
    failure that refuses denies service to a tenant who has done nothing wrong.
    Losing the limiter should cost isolation, not availability.
    """
    unreachable = Redis.from_url("redis://127.0.0.1:1/0", decode_responses=True)
    limiter = ConcurrencyLimiter(unreachable)
    assert await limiter.acquire("unit", 1) is True
    await limiter.release("unit", 1)  # must not raise either


async def test_a_busy_tenants_leak_does_not_drain():
    """The limit of the test below, pinned rather than left as an assumption.

    The TTL is refreshed on every acquire, so it expires only after a tenant has
    been *entirely* idle for its duration. A tenant still sending traffic keeps
    renewing the key that holds its own leaked slot, so the leak is permanent and
    leaks accumulate — and that is the busy tenant, the one with enough traffic
    for a slot to go missing in the first place.

    Draining is real for the abandoned-and-then-quiet case and is not a
    substitute for releasing the slot.
    """
    await _clear("unit")
    redis = Redis.from_url(REDIS_URL, decode_responses=True)
    limiter = ConcurrencyLimiter(redis, ttl_seconds=1)
    try:
        assert await limiter.acquire("unit", 3) is True  # leaked: never released
        deadline = asyncio.get_running_loop().time() + 1.5
        while asyncio.get_running_loop().time() < deadline:
            assert await limiter.acquire("unit", 3) is True
            await limiter.release("unit", 3)
            await asyncio.sleep(0.05)

        assert await limiter.peek("unit") == 1, (
            "the leaked slot drained under traffic; this test no longer pins "
            "the limitation it was written for"
        )
    finally:
        await redis.delete(limiter.key("unit"))
        await redis.aclose()


async def test_an_abandoned_counter_drains_rather_than_leaking():
    """A crash between acquire and release must not consume capacity forever.

    True for a tenant that then goes quiet. See the test above for what this
    does not cover.
    """
    await _clear("unit")
    redis = Redis.from_url(REDIS_URL, decode_responses=True)
    limiter = ConcurrencyLimiter(redis, ttl_seconds=1)
    try:
        assert await limiter.acquire("unit", 1) is True
        assert await limiter.acquire("unit", 1) is False  # at capacity
        await asyncio.sleep(1.2)  # holder never released
        assert await limiter.acquire("unit", 1) is True  # capacity came back
    finally:
        await redis.delete(limiter.key("unit"))
        await redis.aclose()


# -- through the gateway -----------------------------------------------------


async def test_a_tenant_over_its_ceiling_is_refused_without_reaching_the_backend(stub: StubBackend):
    """The refusal has to happen *before* dispatch or it bounds nothing."""
    await _clear()
    stub.first_chunk_delay = 0.6
    spec = spec_for(stub, "only", model="stub-model")
    settings = _settings()
    from llm_control_plane.auth import issue_token

    async for client, _ in make_gateway(settings, [spec], principals=_principals(2)):
        token = issue_token(settings, "t", tenant_id="capped")
        headers = {"authorization": f"Bearer {token}"}
        responses = await asyncio.gather(
            *[client.post("/v1/chat/completions", json=_body(), headers=headers) for _ in range(5)]
        )

        codes = sorted(r.status_code for r in responses)
        assert codes.count(200) == 2, f"expected 2 admitted, got {codes}"
        assert codes.count(429) == 3
        assert stub.call_count == 2, "refused requests still reached the backend"

        refused = next(r for r in responses if r.status_code == 429)
        assert refused.headers["x-tenant-in-flight-limit"] == "2"
        # Seconds, not the month-end a quota rejection would give: this clears
        # as soon as one of the tenant's own requests finishes.
        assert refused.headers["retry-after"] == "1"
    await _clear()


async def test_slots_are_returned_so_a_capped_tenant_keeps_working(stub: StubBackend):
    """The failure this guards is slow and silent.

    A cap that admits correctly but leaks slots degrades a tenant to nothing over
    time; it does not error, it just gets quieter. Sequential requests through a
    limit of 1 must all succeed.
    """
    await _clear()
    spec = spec_for(stub, "only", model="stub-model")
    settings = _settings()
    from llm_control_plane.auth import issue_token

    async for client, _ in make_gateway(settings, [spec], principals=_principals(1)):
        token = issue_token(settings, "t", tenant_id="capped")
        headers = {"authorization": f"Bearer {token}"}
        for _ in range(6):
            response = await client.post("/v1/chat/completions", json=_body(), headers=headers)
            assert response.status_code == 200
        assert await _peek("capped") == 0
    await _clear()


async def test_a_refused_request_does_not_consume_a_slot_on_its_way_out(stub: StubBackend):
    """A quota denial must not leave the counter incremented.

    The slot is taken after admission precisely so this cannot happen; a request
    refused for budget never holds one, and under a burst that churn is exactly
    when the counter matters.
    """
    await _clear("broke")
    # A *priced* model name so the quota check has something to refuse. The
    # backend is still the stub; only the rate-card lookup cares about the name.
    spec = spec_for(stub, "only", model="llama3.2:1b")
    settings = _settings()
    principals = PrincipalStore(
        {
            "t": Principal(
                subject="t",
                tenant_id="broke",
                monthly_usd_quota=0.0,
                allowed_models=("llama3.2:1b",),
                max_in_flight=2,
            )
        }
    )
    from llm_control_plane.auth import issue_token

    async for client, _ in make_gateway(settings, [spec], principals=principals):
        token = issue_token(settings, "t", tenant_id="broke")
        response = await client.post(
            "/v1/chat/completions",
            json={"model": "llama3.2:1b", "messages": [{"role": "user", "content": "hi"}]},
            headers={"authorization": f"Bearer {token}"},
        )
        assert response.status_code == 429  # quota, not concurrency
        assert await _peek("broke") == 0
    await _clear("broke")


async def test_a_refusal_is_logged_as_a_decision_and_not_as_an_error(stub: StubBackend, db_reader):
    """A cap doing its job must not read as a gateway fault.

    ``TenantAtCapacity`` fell through ``_decision_for`` to the ``error`` default,
    so the decision log — the one place the difference is recorded — could not
    tell a deliberate refusal from a broken gateway. It also made the refusals
    uncountable: ``summarize_noisy.py`` segments arms by ``decision``, so a whole
    arm's rejections were invisible in the per-tenant table.
    """
    await _clear()
    stub.first_chunk_delay = 0.6
    spec = spec_for(stub, "only", model="stub-model")
    settings = _settings()
    from llm_control_plane.auth import issue_token

    async for client, _ in make_gateway(settings, [spec], principals=_principals(1)):
        token = issue_token(settings, "t", tenant_id="capped")
        headers = {"authorization": f"Bearer {token}"}
        trace = "cap-decision-" + os.urandom(6).hex()
        responses = await asyncio.gather(
            *[
                client.post(
                    "/v1/chat/completions",
                    json=_body(),
                    headers={**headers, "x-trace-id": trace},
                )
                for _ in range(3)
            ]
        )
        refused = [r for r in responses if r.status_code == 429]
        assert refused, "expected at least one refusal to log"

        rows = await db_reader(trace, expect=3)
        decisions = sorted(r["decision"] for r in rows)
        assert decisions.count("deny_concurrency") == len(refused)
        assert "error" not in decisions
    await _clear()


async def test_no_limit_configured_means_no_cap(stub: StubBackend):
    """Unlimited stays the default, so this cannot silently throttle anyone."""
    await _clear()
    stub.first_chunk_delay = 0.3
    spec = spec_for(stub, "only", model="stub-model")
    settings = _settings()
    from llm_control_plane.auth import issue_token

    async for client, _ in make_gateway(settings, [spec], principals=_principals(None)):
        token = issue_token(settings, "t", tenant_id="capped")
        headers = {"authorization": f"Bearer {token}"}
        responses = await asyncio.gather(
            *[client.post("/v1/chat/completions", json=_body(), headers=headers) for _ in range(4)]
        )
        assert [r.status_code for r in responses] == [200] * 4
    await _clear()
