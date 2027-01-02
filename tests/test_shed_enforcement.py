"""Shedding, through a live gateway.

The unit tests next door pin when the controller *decides* to shed. These pin
what the gateway does with that decision, which is a different set of risks:

**It must not arm on a flag.** Every other feature here switches on when
configured. This one needs a measurement on disk covering the models actually
configured, and the default state of a fresh checkout has no such file.

**It must not be silent.** A downgrade changes what the caller receives. It is
on the response, in the decision log, and in a metric — and the log has to
record the served model, or the spend the feature exists to reduce is recorded
at the rate of the model it was shed away from.

**It must not widen anything.** Shedding reorders candidates the policy stage
already produced. It cannot add one, so it cannot reach a model the caller was
not entitled to.
"""

from __future__ import annotations

import asyncio
import json
import uuid

import pytest

from llm_control_plane.config import BackendSpec, Settings
from llm_control_plane.cost import usd_cost

from .conftest import TEST_DATABASE_URL, make_gateway
from .stub_backend import StubBackend

# Real rate-card models on stub backends: the stub ignores the model name in the
# request, and pricing a shed request correctly is one of the things being
# tested here, so "stub-model" (which has no rate) would hide it.
EXPENSIVE = "phi3:mini"
CHEAP = "llama3.2:1b"


def _report(tmp_path, **kwargs) -> str:
    body = {
        "expensive_model": EXPENSIVE,
        "cheap_model": CHEAP,
        "n": 115,
        "delta": 0.04,
        "delta_ci95_high": 0.08,
        "cheaper_per_answer": True,
        "faster_per_answer": True,
        "generated_at": "2026-08-01T00:00:00+00:00",
    }
    body.update(kwargs)
    path = tmp_path / "shed_quality.json"
    path.write_text(json.dumps(body))
    return str(path)


def _settings(**kwargs) -> Settings:
    base = {
        "database_url": TEST_DATABASE_URL,
        "auth_required": False,
        "shed_enabled": True,
        # Well below anything the stub produces, so the test controls pressure by
        # setting the health window rather than by being slow.
        "shed_latency_high_s": 2.0,
        "shed_latency_low_s": 1.0,
    }
    base.update(kwargs)
    return Settings(**base)


def _backends(stub: StubBackend, stub_b: StubBackend) -> list[BackendSpec]:
    """Two tiers on two stubs. `cheapest` ordering puts CHEAP ahead of EXPENSIVE."""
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


def _body(model: str = EXPENSIVE) -> dict:
    return {"model": model, "messages": [{"role": "user", "content": "shed me"}]}


def _apply_pressure(app, backend: str = "expensive", seconds: float = 9.0) -> None:
    """Fill a backend's rolling window with slow observations.

    Set directly rather than produced by slow stub responses: the window needs
    at least five samples before p95 means anything, and generating them through
    the gateway would shed the sixth request onwards for reasons the test did not
    choose.
    """
    health = app.state.service.health[backend]
    for _ in range(20):
        health.observe(seconds)


# -- it does not arm without evidence ----------------------------------------


async def test_no_report_means_no_shedding(stub: StubBackend, stub_b: StubBackend):
    """The default state of a fresh checkout."""
    settings = _settings(shed_quality_report="evals/results/does-not-exist.json")
    async for client, app in make_gateway(settings, _backends(stub, stub_b)):
        assert app.state.service.shedder is None
        assert app.state.service.shed_pair is None

        _apply_pressure(app)
        response = await client.post(
            "/v1/chat/completions",
            json=_body(),
            headers={"x-lcp-allow-downgrade": "1"},
        )

    assert response.status_code == 200
    assert "x-lcp-shed" not in response.headers


async def test_a_report_for_models_this_gateway_does_not_serve_does_not_arm(
    stub: StubBackend, stub_b: StubBackend, tmp_path
):
    """Measuring two other models must not license shedding between these two."""
    settings = _settings(
        shed_quality_report=_report(
            tmp_path, expensive_model="mistral:latest", cheap_model="qwen3.5:0.8b"
        )
    )
    async for _, app in make_gateway(settings, _backends(stub, stub_b)):
        assert app.state.service.shed_pair is None


async def test_a_delta_over_tolerance_does_not_arm(
    stub: StubBackend, stub_b: StubBackend, tmp_path
):
    settings = _settings(
        shed_quality_report=_report(tmp_path, delta=0.30, delta_ci95_high=0.41),
        shed_max_quality_delta=0.10,
    )
    async for _, app in make_gateway(settings, _backends(stub, stub_b)):
        assert app.state.service.shed_pair is None


async def test_a_target_that_costs_more_per_answer_does_not_arm(
    stub: StubBackend, stub_b: StubBackend, tmp_path
):
    """The condition that disqualified this repo's own cheap tier.

    qwen3.5:0.8b reasons before answering, so it bills more tokens per answer
    than the larger model it would be shed from. Quality inside tolerance is not
    sufficient when the substitution costs more than the thing it replaces.
    """
    settings = _settings(shed_quality_report=_report(tmp_path, cheaper_per_answer=False))
    async for _, app in make_gateway(settings, _backends(stub, stub_b)):
        assert app.state.service.shed_pair is None


async def test_shedding_stays_off_when_not_enabled(
    stub: StubBackend, stub_b: StubBackend, tmp_path
):
    """A valid report is evidence, not consent. The operator still has to ask."""
    settings = _settings(shed_enabled=False, shed_quality_report=_report(tmp_path))
    async for _, app in make_gateway(settings, _backends(stub, stub_b)):
        assert app.state.service.shedder is None


# -- consent -----------------------------------------------------------------


async def test_a_named_model_is_not_downgraded_without_consent(
    stub: StubBackend, stub_b: StubBackend, tmp_path
):
    """The router treats a named model as a correctness statement.

    Overriding it here without the caller having agreed would contradict that in
    the one case where the caller cannot tell -- a 200 with a plausible answer
    from something else.
    """
    settings = _settings(shed_quality_report=_report(tmp_path))
    async for client, app in make_gateway(settings, _backends(stub, stub_b)):
        assert app.state.service.shed_pair == (EXPENSIVE, CHEAP)
        _apply_pressure(app)
        response = await client.post("/v1/chat/completions", json=_body())

    assert response.status_code == 200
    assert "x-lcp-shed" not in response.headers


async def test_consent_permits_the_downgrade(stub: StubBackend, stub_b: StubBackend, tmp_path):
    settings = _settings(shed_quality_report=_report(tmp_path))
    async for client, app in make_gateway(settings, _backends(stub, stub_b)):
        _apply_pressure(app)
        response = await client.post(
            "/v1/chat/completions",
            json=_body(),
            headers={"x-lcp-allow-downgrade": "true"},
        )

    assert response.status_code == 200
    assert response.headers["x-lcp-shed"] == f"{EXPENSIVE}->{CHEAP}"
    assert response.headers["x-lcp-shed-reason"] == "latency"
    assert stub_b.calls[-1]["body"]["model"] == CHEAP


async def test_consent_can_be_waived_fleet_wide(stub: StubBackend, stub_b: StubBackend, tmp_path):
    """For an operator whose callers agreed out of band. Off by default."""
    settings = _settings(shed_quality_report=_report(tmp_path), shed_require_consent=False)
    async for client, app in make_gateway(settings, _backends(stub, stub_b)):
        _apply_pressure(app)
        response = await client.post("/v1/chat/completions", json=_body())

    assert response.headers["x-lcp-shed"] == f"{EXPENSIVE}->{CHEAP}"


# -- no pressure, no shedding ------------------------------------------------


async def test_an_unpressured_gateway_serves_what_was_asked_for(
    stub: StubBackend, stub_b: StubBackend, tmp_path
):
    """Armed is not the same as shedding. Nothing is downgraded on a quiet gateway."""
    settings = _settings(shed_quality_report=_report(tmp_path))
    async for client, app in make_gateway(settings, _backends(stub, stub_b)):
        assert app.state.service.shed_pair == (EXPENSIVE, CHEAP)
        response = await client.post(
            "/v1/chat/completions",
            json=_body(),
            headers={"x-lcp-allow-downgrade": "1"},
        )

    assert "x-lcp-shed" not in response.headers


# -- what the log records ----------------------------------------------------


async def test_the_log_records_the_model_that_answered_and_the_one_asked_for(
    stub: StubBackend, stub_b: StubBackend, tmp_path, db_reader
):
    """Both, in separate columns, and the cost follows the served one.

    Leaving `model` as the requested one would price a shed request at the rate
    of the model it was shed away from, so spend shedding would save nothing in
    the only place anybody checks. Dropping the requested one instead would lose
    the fact that a substitution happened at all.
    """
    settings = _settings(shed_quality_report=_report(tmp_path))
    # Unique per run: the decision log outlives the test process, and a fixed id
    # would read back this row plus every earlier run's copy of it.
    trace = f"shed-log-{uuid.uuid4().hex}"
    async for client, app in make_gateway(settings, _backends(stub, stub_b)):
        _apply_pressure(app)
        await client.post(
            "/v1/chat/completions",
            json=_body(),
            headers={"x-lcp-allow-downgrade": "1", "x-trace-id": trace},
        )

    rows = await db_reader(trace)
    assert len(rows) == 1
    row = rows[0]
    assert row["shed_from"] == EXPENSIVE
    assert row["shed_reason"] == "latency"
    assert row["model"] == CHEAP, "priced and reported as the model it was shed from"
    assert row["backend"] == "cheap"
    assert "shed:latency" in (row["routing_rule"] or "")

    expected = usd_cost(CHEAP, row["tokens_in"], row["tokens_out"])
    assert row["usd_cost"] == pytest.approx(expected)
    assert usd_cost(EXPENSIVE, row["tokens_in"], row["tokens_out"]) > expected, (
        "the fixture no longer has a cheaper target; this test proves nothing"
    )


async def test_an_unshed_request_leaves_the_columns_null(
    stub: StubBackend, stub_b: StubBackend, tmp_path, db_reader
):
    """Null means 'not shed', so it must not be written speculatively."""
    settings = _settings(shed_quality_report=_report(tmp_path))
    trace = f"shed-log-{uuid.uuid4().hex}"
    async for client, _ in make_gateway(settings, _backends(stub, stub_b)):
        await client.post(
            "/v1/chat/completions",
            json=_body(),
            headers={"x-lcp-allow-downgrade": "1", "x-trace-id": trace},
        )

    row = (await db_reader(trace))[0]
    assert row["shed_from"] is None
    assert row["shed_reason"] is None


# -- spend pressure ----------------------------------------------------------


async def test_a_tenant_near_its_ceiling_is_downgraded_rather_than_refused(
    stub: StubBackend, stub_b: StubBackend, tmp_path
):
    """The second trigger, and the one in this project's original pitch.

    A tenant at 95% of its budget gets a cheaper answer instead of a full-price
    one now and a 429 shortly after.
    """
    settings = _settings(shed_quality_report=_report(tmp_path))
    async for client, app in make_gateway(settings, _backends(stub, stub_b)):
        # No latency pressure at all; the backend is quiet and fast.
        app.state.service.shedder.observe_quota("auth-disabled", used_usd=9.5, limit_usd=10.0)
        response = await client.post(
            "/v1/chat/completions",
            json=_body(),
            headers={"x-lcp-allow-downgrade": "1"},
        )

    assert response.headers["x-lcp-shed"] == f"{EXPENSIVE}->{CHEAP}"
    assert response.headers["x-lcp-shed-reason"] == "spend"


# -- it cannot widen anything ------------------------------------------------


async def test_shedding_cannot_reach_a_model_the_caller_may_not_use(
    stub: StubBackend, stub_b: StubBackend, tmp_path
):
    """Reorders the candidate list, never adds to it.

    The list handed to it has already been filtered by entitlement and by the
    breakers, so a target that is not in it is not a target. Here the principal
    is allowed only the expensive model, so there is nothing to shed to and the
    request is served normally rather than downgraded to a model it was refused.
    """
    from llm_control_plane.auth import issue_token
    from llm_control_plane.principals import Principal, PrincipalStore

    only_expensive = PrincipalStore(
        {
            "narrow": Principal(
                subject="narrow",
                tenant_id="narrow",
                monthly_usd_quota=1000.0,
                allowed_models=(EXPENSIVE,),
            ),
        }
    )
    settings = _settings(
        shed_quality_report=_report(tmp_path),
        auth_required=True,
        jwt_secret="test-secret-for-shedding",
        # The legacy allow-list path: this test is about entitlement bounding
        # the shed target, and a policy file would decide entitlement instead.
        # A named-but-absent path, not "": Path("") is Path("."), which exists,
        # so a blank setting makes the loader try to parse the working directory.
        policy_file="config/no-policy-for-this-test.yaml",
    )
    token = issue_token(settings, "narrow", tenant_id="narrow")
    async for client, app in make_gateway(
        settings, _backends(stub, stub_b), principals=only_expensive
    ):
        _apply_pressure(app)
        response = await client.post(
            "/v1/chat/completions",
            json=_body(),
            headers={"authorization": f"Bearer {token}", "x-lcp-allow-downgrade": "1"},
        )

    assert response.status_code == 200
    assert "x-lcp-shed" not in response.headers


async def test_the_displaced_backend_stays_available_for_failover(
    stub: StubBackend, stub_b: StubBackend, tmp_path
):
    """Shedding is a preference under pressure, not a prohibition.

    If the cheaper backend then fails, an expensive answer beats no answer, so
    the model that was shed away from stays in the list behind it.
    """
    settings = _settings(shed_quality_report=_report(tmp_path))
    async for client, app in make_gateway(settings, _backends(stub, stub_b)):
        _apply_pressure(app)
        stub_b.status_code = 503  # the shed target is broken
        response = await client.post(
            "/v1/chat/completions",
            json=_body(),
            headers={"x-lcp-allow-downgrade": "1"},
        )

    assert response.status_code == 200, "no failover back to the displaced backend"


async def test_a_recovered_backend_answers_again(stub: StubBackend, stub_b: StubBackend, tmp_path):
    settings = _settings(shed_quality_report=_report(tmp_path), shed_recovery_seconds=0.2)
    answered = []
    async for client, app in make_gateway(settings, _backends(stub, stub_b)):
        _apply_pressure(app)
        for request in range(9):
            response = await client.post(
                "/v1/chat/completions", json=_body(), headers={"x-lcp-allow-downgrade": "1"}
            )
            answered.append(CHEAP if "x-lcp-shed" in response.headers else EXPENSIVE)
            if request == 0:
                await asyncio.sleep(0.3)
        assert app.state.service.shedder.is_shedding("expensive") is False

    assert answered == [CHEAP] + [EXPENSIVE] * 8


async def test_a_hang_up_counts_as_slow_but_never_as_fast(
    stub: StubBackend, stub_b: StubBackend, tmp_path
):
    """Otherwise impatient clients pass a slow backend's recovery trial for it."""
    settings = _settings(shed_quality_report=_report(tmp_path), shed_latency_low_s=0.5)
    stub.inter_chunk_delay = 0.2
    async for client, app in make_gateway(settings, _backends(stub, stub_b)):
        health = app.state.service.health["expensive"]
        for patience in (0.0, 0.7):
            async with client.stream(
                "POST", "/v1/chat/completions", json={**_body(), "stream": True}
            ) as response:
                lines = response.aiter_lines()
                await anext(lines)
                await asyncio.sleep(patience)
            await asyncio.sleep(0.3)

        assert health.samples == 1
        assert health.mean() > 0.5
