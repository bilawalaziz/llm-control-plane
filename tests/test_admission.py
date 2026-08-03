"""Pre-flight admission control through the full request path.

Includes the token-estimator error measurement. The estimator is wrong by
construction -- ``cl100k_base`` is not the tokeniser any of these models use --
so the tests assert that the error is *measured and bounded*, not that it is
zero.
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from redis.asyncio import Redis

from llm_control_plane.auth import issue_token
from llm_control_plane.config import Settings
from llm_control_plane.estimation import (
    _encoding,
    effective_max_tokens,
    estimate_prompt_tokens,
    warm_encoding,
)
from llm_control_plane.principals import PrincipalStore

from .conftest import TEST_DATABASE_URL, make_gateway, spec_for

REDIS_URL = "redis://localhost:6380/0"

# Admission tests use a *priced* model name. The stub does not care what it is
# called, but the rate card does: a model with no rate-card entry has a modelled
# cost of zero, so nothing it does can ever consume quota. Testing admission
# against an unpriced model would test nothing at all.
PRICED_MODEL = "llama3.2:1b"

PRINCIPALS = [
    {
        "subject": "rich",
        "tenant_id": "rich-co",
        "monthly_usd_quota": 1000.0,
        "allowed_models": [PRICED_MODEL],
        "max_output_tokens": 128,
    },
    {
        # Quota small enough that a single capped request exhausts it.
        "subject": "broke",
        "tenant_id": "broke-co",
        "monthly_usd_quota": 1e-9,
        "allowed_models": [PRICED_MODEL],
    },
]

BODY = {"model": PRICED_MODEL, "messages": [{"role": "user", "content": "hello there"}]}


@pytest.fixture
def admission_settings() -> Settings:
    return Settings(
        database_url=TEST_DATABASE_URL,
        redis_url=REDIS_URL,
        enabled_backends="cheap",
        auth_required=True,
        jwt_secret="test-secret-for-admission-tests",
        max_output_tokens_cap=256,
    )


@pytest_asyncio.fixture
async def clean_quota():
    """Each test gets fresh counters; a leftover reservation would mask a bug."""
    client = Redis.from_url(REDIS_URL, decode_responses=True)
    keys = [k async for k in client.scan_iter("lcp:quota:*")]
    if keys:
        await client.delete(*keys)
    try:
        yield client
    finally:
        await client.aclose()


@pytest_asyncio.fixture
async def adm_gateway(admission_settings, stub, clean_quota):
    store = PrincipalStore.from_dicts(PRINCIPALS)
    spec = spec_for(stub, "stub", model=PRICED_MODEL)
    async for item in make_gateway(admission_settings, [spec], principals=store):
        yield item


def bearer(settings: Settings, subject: str, tenant_id: str) -> dict:
    return {"Authorization": f"Bearer {issue_token(settings, subject, tenant_id=tenant_id)}"}


# -- estimator ---------------------------------------------------------------


def test_effective_max_tokens_takes_the_smallest_cap():
    assert effective_max_tokens(1000, 512, 128) == 128
    assert effective_max_tokens(64, 512, 128) == 64
    assert effective_max_tokens(None, 512, 128) == 128, "an absent max_tokens must not be unbounded"
    assert effective_max_tokens(None, 512, None) == 512


def test_estimate_scales_with_prompt_size():
    short = estimate_prompt_tokens([{"role": "user", "content": "hi"}])
    long = estimate_prompt_tokens([{"role": "user", "content": "hi " * 500}])
    assert 0 < short < long


# -- admission ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_request_within_quota_is_admitted_with_headers(adm_gateway, admission_settings):
    client, _ = adm_gateway
    response = await client.post(
        "/v1/chat/completions",
        json=dict(BODY),
        headers=bearer(admission_settings, "rich", "rich-co"),
    )
    assert response.status_code == 200
    assert response.headers["x-ratelimit-limit"] == f"{1000.0:.6f}"
    assert float(response.headers["x-ratelimit-remaining"]) < 1000.0
    assert response.headers["x-ratelimit-unit"] == "usd"
    assert "x-quota-remaining-usd" in response.headers


@pytest.mark.asyncio
async def test_exhausted_quota_returns_429_and_never_calls_upstream(
    adm_gateway, admission_settings, stub, db_reader
):
    client, _ = adm_gateway
    response = await client.post(
        "/v1/chat/completions",
        json=dict(BODY),
        headers=bearer(admission_settings, "broke", "broke-co"),
    )
    assert response.status_code == 429
    assert stub.call_count == 0, "we paid for a request we had already decided to refuse"

    assert response.headers["x-ratelimit-limit"] == f"{1e-9:.6f}"
    assert response.headers["x-ratelimit-remaining"] == f"{1e-9:.6f}"
    assert int(response.headers["x-ratelimit-reset"]) > 0
    assert int(response.headers["retry-after"]) > 0
    assert response.headers["x-quota-used-usd"] == f"{0.0:.6f}"

    rows = await db_reader(response.headers["x-trace-id"])
    assert rows[0]["decision"] == "deny_quota"
    assert rows[0]["est_tokens_in"] is not None, "the estimate that caused the refusal is logged"


@pytest.mark.asyncio
async def test_max_tokens_is_capped_before_the_upstream_sees_it(
    adm_gateway, admission_settings, stub
):
    """The principal's cap is 128; the request asks for 100000."""
    client, _ = adm_gateway
    body = dict(BODY, max_tokens=100_000)
    response = await client.post(
        "/v1/chat/completions",
        json=body,
        headers=bearer(admission_settings, "rich", "rich-co"),
    )
    assert response.status_code == 200
    assert stub.calls[-1]["body"]["max_tokens"] == 128


@pytest.mark.asyncio
async def test_reservation_is_settled_down_to_actual_usage(
    adm_gateway, admission_settings, clean_quota
):
    """The worst case is reserved up front and the unused part is returned.

    Settlement is polled from Redis rather than awaited on the service's own
    queue: the gateway runs in another thread with its own event loop, and
    joining an asyncio.Queue that belongs to a different loop simply never
    returns. That mistake cost a hung test run, so it is written down here.
    """
    import asyncio

    client, _app = adm_gateway
    response = await client.post(
        "/v1/chat/completions",
        json=dict(BODY),
        headers=bearer(admission_settings, "rich", "rich-co"),
    )
    assert response.status_code == 200
    reserved = float(response.headers["x-quota-used-usd"])
    assert reserved > 0.0, "nothing was reserved, so there is nothing to settle"

    settled = reserved
    for _ in range(100):
        keys = [k async for k in clean_quota.scan_iter("lcp:quota:rich-co:*")]
        settled = float(await clean_quota.get(keys[0])) if keys else 0.0
        if settled < reserved:
            break
        await asyncio.sleep(0.05)

    assert settled < reserved, (
        f"settled {settled} was not below the reserved worst case {reserved}; "
        "the reservation was never reconciled"
    )
    assert settled > 0.0, "settlement refunded more than it should have"


@pytest.mark.asyncio
async def test_estimate_error_is_recorded_against_actual_usage(
    adm_gateway, admission_settings, stub, db_reader
):
    """est_tokens_in and tokens_in both land in the decision log, per request.

    That pairing is the whole basis of the error distribution reported in the
    README; without both columns the claim would be unfalsifiable.
    """
    client, _ = adm_gateway
    response = await client.post(
        "/v1/chat/completions",
        json=dict(BODY),
        headers=bearer(admission_settings, "rich", "rich-co"),
    )
    assert response.status_code == 200
    rows = await db_reader(response.headers["x-trace-id"])
    row = rows[0]
    assert row["est_tokens_in"] > 0
    assert row["tokens_in"] == stub.prompt_tokens
    assert row["est_usd_cost"] is not None
    # The estimate must be in the right ballpark; it is a different tokeniser,
    # so it is not expected to match.
    assert 0.2 <= row["est_tokens_in"] / row["tokens_in"] <= 5.0


def test_the_tokeniser_is_resident_after_a_warm(monkeypatch):
    """Without this the download lands on the first caller, not on startup.

    `tiktoken.get_encoding` fetches the BPE file over the network and caches it
    in /tmp, which a reboot clears. Measured on this host: the first request
    through a freshly started gateway took 13.9 s against 161 ms for every
    request after it, and the ops page reported that single sample as a p95 of
    11 s. `GatewayService.start` warms it; this pins that the warm actually
    leaves it cached rather than merely not raising.
    """
    _encoding.cache_clear()
    assert warm_encoding("cl100k_base") is True
    assert _encoding.cache_info().currsize == 1


def test_a_tokeniser_that_cannot_be_fetched_does_not_stop_the_gateway(monkeypatch):
    """Fail open, and say so in the log.

    A gateway that refuses to start because a tokeniser download failed is a
    worse trade than one that starts and refuses the requests it cannot price —
    which is what the request path already does. The direction is asserted here
    because it is never exercised in normal operation.
    """
    import tiktoken

    _encoding.cache_clear()

    def unreachable(name: str):
        raise OSError("no route to host")

    monkeypatch.setattr(tiktoken, "get_encoding", unreachable)
    assert warm_encoding("cl100k_base") is False
    _encoding.cache_clear()
