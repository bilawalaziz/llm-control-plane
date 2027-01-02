"""What a failed-over request costs, and which model the log says answered it.

Failover can move a request across tiers. When it does, two things have to stay
true and only one of them used to be.

**The cost has to follow the model that generated the tokens.** A request that
fell back from a 3.8B model to a 1.2B one and was billed at the larger model's
rate overstates spend, overcharges the tenant's quota, and does it silently —
the row looks ordinary and the arithmetic is internally consistent.

**The log still has to say what the caller asked for.** Fixing the first by
overwriting `model` would destroy that, so the requested model gets its own
column rather than being inferred from a string in `routing_rule`.

The shedding path already did both. This is the same problem on the path that
was not built for it.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest

from llm_control_plane.config import BackendSpec, Settings
from llm_control_plane.cost import usd_cost

from .conftest import TEST_DATABASE_URL, make_gateway
from .stub_backend import StubBackend

# Two real rate-card models, so the mispricing is a number rather than a zero.
EXPENSIVE = "phi3:mini"
CHEAP = "llama3.2:1b"


def _settings(**kwargs) -> Settings:
    base = {"database_url": TEST_DATABASE_URL, "auth_required": False}
    base.update(kwargs)
    return Settings(**base)


def _tiers(stub: StubBackend, stub_b: StubBackend) -> list[BackendSpec]:
    """The expensive backend first, the cheap one behind it as failover."""
    return [
        BackendSpec(
            name="expensive",
            base_url=stub.base_url,
            model=EXPENSIVE,
            tier="expensive",
            quality=3,
            timeout_s=10.0,
            connect_timeout_s=2.0,
        ),
        BackendSpec(
            name="cheap",
            base_url=stub_b.base_url,
            model=CHEAP,
            tier="mid",
            quality=2,
            timeout_s=10.0,
            connect_timeout_s=2.0,
        ),
    ]


def _body(stream: bool) -> dict:
    return {
        "model": EXPENSIVE,
        "messages": [{"role": "user", "content": "price me correctly"}],
        "stream": stream,
    }


async def _run(stub, stub_b, *, stream: bool, db_reader) -> dict:
    """One request that fails over from the expensive tier to the cheap one."""
    stub.status_code = 503
    trace = f"failover-{uuid.uuid4().hex}"
    async for client, _ in make_gateway(_settings(), _tiers(stub, stub_b)):
        response = await client.post(
            "/v1/chat/completions",
            json=_body(stream),
            headers={"x-trace-id": trace},
        )
        assert response.status_code == 200, response.text

    rows = await db_reader(trace)
    assert len(rows) == 1
    return rows[0]


async def _stored(app) -> None:
    """A streamed answer is cached on a detached task, on the server's own loop."""
    async with asyncio.timeout(5):
        while app.state.service._pending_teardown:
            await asyncio.sleep(0.01)


# -- what the backend is asked for ---------------------------------------------


@pytest.mark.parametrize("stream", [False, True])
async def test_the_failover_backend_is_asked_for_the_model_it_serves(
    stub: StubBackend, stub_b: StubBackend, db_reader, stream: bool
):
    """Read off the wire. Sending the caller's name instead ran the original
    model while the log and the price named this one."""
    await _run(stub, stub_b, stream=stream, db_reader=db_reader)

    assert stub.calls[-1]["body"]["model"] == EXPENSIVE
    assert stub_b.calls[-1]["body"]["model"] == CHEAP


@pytest.mark.parametrize("stream", [False, True])
async def test_a_failover_answer_is_not_cached_as_the_model_that_was_named(
    stub: StubBackend, stub_b: StubBackend, stream: bool
):
    """Otherwise one blip keeps serving the smaller model's answer, for the whole
    cache TTL, to callers who named the larger one."""
    settings = _settings(cache_enabled=True)
    async for client, app in make_gateway(settings, _tiers(stub, stub_b)):
        stub.status_code = 503
        await client.post("/v1/chat/completions", json=_body(stream))
        await _stored(app)
        assert stub_b.call_count == 1

        stub.status_code = 200
        for expected in ("miss", "hit"):
            response = await client.post("/v1/chat/completions", json=_body(stream))
            await _stored(app)
            assert response.headers["x-lcp-cache"] == expected


# -- the cost ----------------------------------------------------------------


@pytest.mark.parametrize("stream", [False, True])
async def test_a_failed_over_request_is_priced_at_the_model_that_answered(
    stub: StubBackend, stub_b: StubBackend, db_reader, stream: bool
):
    """Both paths, because they fail over in different places.

    ``run_complete`` walks the candidate list in a loop; ``run_stream`` moves
    ``spec`` forward inside a while loop and can only do it before the first
    byte reaches the client. Each updated ``record.backend`` and neither updated
    ``record.model``, so the two paths shared one bug in two spellings.
    """
    row = await _run(stub, stub_b, stream=stream, db_reader=db_reader)

    assert row["backend"] == "cheap"
    assert row["attempts"] == 2
    assert row["model"] == CHEAP, "priced at the model it failed away from"

    expected = usd_cost(CHEAP, row["tokens_in"], row["tokens_out"])
    assert row["usd_cost"] == pytest.approx(expected)

    overcharge = usd_cost(EXPENSIVE, row["tokens_in"], row["tokens_out"])
    assert overcharge > expected, (
        "the fixture no longer has two differently-priced tiers, so this test "
        "would pass even with the bug present"
    )


# -- what was asked for --------------------------------------------------------


@pytest.mark.parametrize("stream", [False, True])
async def test_the_log_still_records_the_model_the_caller_asked_for(
    stub: StubBackend, stub_b: StubBackend, db_reader, stream: bool
):
    """Its own column, not parsed back out of `routing_rule`.

    `routing_rule` does carry `explicit-model:phi3:mini`, but recovering a model
    name from it means splitting a string on a colon that the model name itself
    contains. An audit log should answer its questions without that.
    """
    row = await _run(stub, stub_b, stream=stream, db_reader=db_reader)

    assert row["requested_model"] == EXPENSIVE
    assert row["model"] == CHEAP


async def test_a_request_that_named_no_model_has_no_requested_model(
    stub: StubBackend, stub_b: StubBackend, db_reader
):
    """Null, not the model the router happened to pick.

    Writing the routed model here would make every request look explicit and
    erase the distinction the consent rule in shedding depends on.

    The `model` assertion below is the expensive half of this bug. `model` was
    seeded from the request and never updated, so a request that named nothing
    left it as the empty string — and `usd_cost("")` is 0.0. Every request that
    used the routing policy instead of naming a model was therefore **logged as
    free and refunded its entire quota reservation**. The routing policy exists
    precisely to serve requests that name no model.
    """
    trace = f"failover-{uuid.uuid4().hex}"
    async for client, _ in make_gateway(_settings(), _tiers(stub, stub_b)):
        response = await client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "anything"}]},
            headers={"x-trace-id": trace},
        )
        assert response.status_code == 200, response.text

    row = (await db_reader(trace))[0]
    assert row["requested_model"] is None
    assert [c["body"].get("model") for c in stub.calls + stub_b.calls] == [row["model"]]
    assert row["model"] != "", "an unnamed request is priced at usd_cost('') = 0"
    assert row["usd_cost"] == pytest.approx(
        usd_cost(row["model"], row["tokens_in"], row["tokens_out"])
    )
    assert row["usd_cost"] > 0


async def test_an_ordinary_request_is_unchanged(stub: StubBackend, stub_b: StubBackend, db_reader):
    """No failover, no substitution: both columns name the same model."""
    trace = f"failover-{uuid.uuid4().hex}"
    async for client, _ in make_gateway(_settings(), _tiers(stub, stub_b)):
        response = await client.post(
            "/v1/chat/completions",
            json=_body(stream=False),
            headers={"x-trace-id": trace},
        )
        assert response.status_code == 200

    row = (await db_reader(trace))[0]
    assert row["requested_model"] == EXPENSIVE
    assert row["model"] == EXPENSIVE
    assert row["attempts"] == 1
    assert row["shed_from"] is None


# -- the two substitutions stay distinguishable --------------------------------


async def test_failover_is_not_recorded_as_shedding(
    stub: StubBackend, stub_b: StubBackend, db_reader
):
    """They are different events and the ops view counts them separately.

    Shedding is a deliberate choice made under pressure while the backend was
    healthy. Failover is what happened after one broke. Folding the second into
    `shed_from` would put outage traffic in the shed panel and make a broken
    backend read as a working cost control.
    """
    row = await _run(stub, stub_b, stream=False, db_reader=db_reader)

    assert row["shed_from"] is None
    assert row["shed_reason"] is None
    assert row["attempts"] == 2, "failover is marked by the attempt count"
