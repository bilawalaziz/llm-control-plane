"""Backend selection and failover.

Two things are being pinned here, and they are different:

* **Selection** is pure — given a set of backends, an allow-list and a policy,
  the ordering is deterministic and can be asserted without a network.
* **Failover** is only meaningful against a backend that actually fails, so
  those tests drive real stubs and assert on where the request landed.

The asymmetry between streaming and non-streaming failover is deliberate and is
asserted rather than smoothed over: once a byte has reached the client the
response is committed and no retry is honest.
"""

from __future__ import annotations

import pytest

from llm_control_plane.breaker import CircuitBreaker, State, counts_as_failure
from llm_control_plane.config import Settings
from llm_control_plane.principals import Principal, PrincipalStore
from llm_control_plane.router import BackendHealth, Router, RoutingPolicy

from .conftest import TEST_DATABASE_URL, make_gateway, spec_for
from .stub_backend import StubBackend

pytestmark = pytest.mark.asyncio

ALL = ("cheap-model", "mid-model", "dear-model")


def build_router(policy=RoutingPolicy.CHEAPEST):
    """Three backends whose only differences are the ones the router sorts on."""
    from llm_control_plane.config import BackendSpec

    specs = [
        BackendSpec(
            name="cheap", base_url="http://x", model="cheap-model", tier="cheap", quality=1
        ),
        BackendSpec(name="mid", base_url="http://x", model="mid-model", tier="mid", quality=2),
        BackendSpec(
            name="dear", base_url="http://x", model="dear-model", tier="expensive", quality=3
        ),
    ]
    breakers = {s.name: CircuitBreaker(s.name) for s in specs}
    health = {s.name: BackendHealth(s.name) for s in specs}
    return Router(specs, breakers, health, policy), breakers, health


# -- selection ---------------------------------------------------------------


async def test_cheapest_orders_by_modelled_rate_not_by_tier_label():
    """The ordering must come from the rate card, not from the 'tier' string.

    A tier label is documentation; if the two ever disagree the money is what
    matters, and it is the rate card that decides spend.
    """
    router, _, _ = build_router(RoutingPolicy.CHEAPEST)
    ordered, rule = router.candidates("", ALL, RoutingPolicy.CHEAPEST)
    costs = [router._modelled_unit_cost(spec) for spec in ordered]
    assert costs == sorted(costs)
    assert rule == "policy:cheapest"


async def test_quality_policy_reverses_the_cheapest_ordering():
    router, _, _ = build_router()
    ordered, _ = router.candidates("", ALL, RoutingPolicy.QUALITY)
    assert [s.name for s in ordered] == ["dear", "mid", "cheap"]


async def test_unmeasured_backends_sort_last_under_fastest():
    """'No evidence' must not be treated as 'fast'.

    Sorting an unmeasured backend first is how every request ends up on the one
    backend nobody has ever successfully called.
    """
    router, _, health = build_router()
    for _ in range(10):
        health["dear"].observe(0.5)  # the only backend with any evidence
    ordered, _ = router.candidates("", ALL, RoutingPolicy.FASTEST)
    assert ordered[0].name == "dear"


async def test_explicit_allowed_model_wins_over_policy_order():
    """Naming a model is a correctness statement, not a preference."""
    router, _, _ = build_router()
    ordered, rule = router.candidates("dear-model", ALL, RoutingPolicy.CHEAPEST)
    assert ordered[0].name == "dear"
    assert rule == "explicit-model:dear-model"
    # The others stay behind it as failover targets rather than being discarded.
    assert [s.name for s in ordered[1:]] == ["cheap", "mid"]


async def test_allow_list_filters_before_ordering():
    router, _, _ = build_router()
    ordered, _ = router.candidates("", ("mid-model",), RoutingPolicy.CHEAPEST)
    assert [s.name for s in ordered] == ["mid"]


async def test_empty_allow_list_yields_nothing_rather_than_everything():
    """Fail closed. An unconfigured principal is a misconfiguration, not a wildcard."""
    router, _, _ = build_router()
    ordered, _ = router.candidates("", (), RoutingPolicy.CHEAPEST)
    assert ordered == []


async def test_open_breaker_removes_a_backend_from_selection():
    router, breakers, _ = build_router()
    for _ in range(5):
        breakers["cheap"].record_failure()
    assert breakers["cheap"].state is State.OPEN
    ordered, _ = router.candidates("", ALL, RoutingPolicy.CHEAPEST)
    assert "cheap" not in [s.name for s in ordered]


async def test_an_explicitly_named_backend_is_still_dropped_when_its_breaker_is_open():
    """Asking for a specific model does not override its being broken."""
    router, breakers, _ = build_router()
    for _ in range(5):
        breakers["dear"].record_failure()
    ordered, _ = router.candidates("dear-model", ALL, RoutingPolicy.CHEAPEST)
    assert "dear" not in [s.name for s in ordered]
    assert ordered  # but the caller still gets the rest


# -- breaker state machine ---------------------------------------------------


async def test_breaker_needs_consecutive_failures_not_a_total():
    """One unlucky timeout among successes must not take a backend out."""
    breaker = CircuitBreaker("b", failure_threshold=3)
    breaker.record_failure()
    breaker.record_failure()
    breaker.record_success()  # resets the run
    breaker.record_failure()
    breaker.record_failure()
    assert breaker.state is State.CLOSED
    breaker.record_failure()  # third in a row
    assert breaker.state is State.OPEN


async def test_open_breaker_half_opens_after_the_timeout_then_closes_on_probes():
    now = [1000.0]
    breaker = CircuitBreaker(
        "b",
        failure_threshold=1,
        open_seconds=20.0,
        half_open_successes=2,
        clock=lambda: now[0],
    )
    breaker.record_failure()
    assert breaker.state is State.OPEN
    assert not breaker.allows_request()

    now[0] += 21.0
    assert breaker.state is State.HALF_OPEN
    assert breaker.allows_request()  # probe budget is 2
    breaker.record_success()
    breaker.record_success()
    assert breaker.state is State.CLOSED


async def test_a_failed_probe_reopens_immediately_with_no_partial_credit():
    now = [0.0]
    breaker = CircuitBreaker("b", failure_threshold=1, open_seconds=10.0, clock=lambda: now[0])
    breaker.record_failure()
    now[0] += 11.0
    assert breaker.state is State.HALF_OPEN
    breaker.allows_request()
    breaker.record_failure()
    assert breaker.state is State.OPEN


async def test_client_errors_are_not_evidence_about_backend_health():
    """One tenant's malformed requests must not trip the breaker for everyone."""
    assert counts_as_failure("timeout")
    assert counts_as_failure("http_500")
    assert counts_as_failure("http_429")  # capacity, and still backend evidence
    assert not counts_as_failure("http_400")
    assert not counts_as_failure("http_404")


# -- failover against real backends ------------------------------------------


def _settings() -> Settings:
    return Settings(database_url=TEST_DATABASE_URL, enabled_backends="cheap", auth_required=False)


async def test_non_streaming_request_fails_over_to_the_second_backend(
    stub: StubBackend, stub_b: StubBackend
):
    """Nothing has reached the client yet, so the retry is invisible to it."""
    stub.status_code = 503
    primary = spec_for(stub, "primary", model="stub-model")
    secondary = spec_for(stub_b, "secondary", model="stub-model")

    async for client, app in make_gateway(_settings(), [primary, secondary]):
        response = await client.post(
            "/v1/chat/completions",
            json={"model": "stub-model", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert response.status_code == 200
        assert stub.call_count == 1
        assert stub_b.call_count == 1
        service = app.state.service
        assert service.breakers["primary"].consecutive_failures == 1
        assert service.breakers["secondary"].consecutive_failures == 0


async def test_a_429_sheds_instead_of_moving_the_load_to_the_next_backend(
    stub: StubBackend, stub_b: StubBackend
):
    """Failing over a rate limit is how one hot backend takes down the fleet."""
    stub.status_code = 429
    primary = spec_for(stub, "primary", model="stub-model")
    secondary = spec_for(stub_b, "secondary", model="stub-model")

    async for client, _ in make_gateway(_settings(), [primary, secondary]):
        response = await client.post(
            "/v1/chat/completions",
            json={"model": "stub-model", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert response.status_code == 429
        assert stub.call_count == 1
        assert stub_b.call_count == 0  # deliberately not tried


async def test_every_candidate_failing_surfaces_the_last_error(
    stub: StubBackend, stub_b: StubBackend
):
    stub.status_code = 503
    stub_b.status_code = 503
    primary = spec_for(stub, "primary", model="stub-model")
    secondary = spec_for(stub_b, "secondary", model="stub-model")

    async for client, _ in make_gateway(_settings(), [primary, secondary]):
        response = await client.post(
            "/v1/chat/completions",
            json={"model": "stub-model", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert response.status_code >= 500
        assert stub.call_count == 1
        assert stub_b.call_count == 1


async def test_entitled_caller_gets_503_not_403_when_every_backend_is_open(stub: StubBackend):
    """An outage must not be reported as a permissions problem.

    A 403 tells the caller to fix its credentials, which is the wrong action and
    an expensive one to debug. The distinction is the whole reason the branch
    exists in ``select_candidates``.
    """
    spec = spec_for(stub, "only", model="stub-model")
    principals = PrincipalStore(
        {
            "tenant": Principal(
                subject="tenant",
                tenant_id="t",
                monthly_usd_quota=1000.0,
                allowed_models=("stub-model",),
            )
        }
    )
    settings = _settings()

    async for client, app in make_gateway(settings, [spec], principals=principals):
        for _ in range(5):
            app.state.service.breakers["only"].record_failure()
        response = await client.post(
            "/v1/chat/completions",
            json={"model": "stub-model", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert response.status_code == 503
        assert stub.call_count == 0


async def test_streaming_does_not_retry_once_the_response_is_committed(
    stub: StubBackend, stub_b: StubBackend
):
    """The honest limit of streaming failover.

    Bytes already sent cannot be unsent, and restarting on another backend would
    splice two generations into one answer. The failure is reported in-band
    instead.
    """
    stub.fail_with = RuntimeError("collapse mid-stream")
    primary = spec_for(stub, "primary", model="stub-model")
    secondary = spec_for(stub_b, "secondary", model="stub-model")

    async for client, _ in make_gateway(_settings(), [primary, secondary]):
        async with client.stream(
            "POST",
            "/v1/chat/completions",
            json={
                "model": "stub-model",
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            },
        ) as response:
            body = b"".join([chunk async for chunk in response.aiter_bytes()])

        # It either failed before the first byte (and failed over, so the
        # secondary was tried) or after it (and reported in-band). What must
        # never happen is a silent restart producing two spliced generations.
        if stub_b.call_count == 0:
            assert b"error" in body.lower()


# -- a named model that nothing serves ---------------------------------------


async def test_a_model_no_backend_serves_is_404_not_a_silent_substitution(stub: StubBackend):
    """The failure this guards is quiet, which is what makes it expensive.

    Before this check the request fell through to the policy ordering and was
    answered by whatever else the caller was entitled to -- a different model,
    with nothing in the response saying so. A prompt tuned for one model, an
    eval pinned to it, or a cost forecast built on its rate would all keep
    working and quietly mean something else.

    Reachable in ordinary operation: reduce the enabled backend set and every
    caller still naming a dropped model lands here.
    """
    spec = spec_for(stub, "only", model="served-model")
    principals = PrincipalStore(
        {
            "t": Principal(
                subject="t",
                tenant_id="t",
                monthly_usd_quota=1000.0,
                # Entitled to both, so this cannot be mistaken for a policy denial.
                allowed_models=("served-model", "dropped-model"),
            )
        }
    )
    from llm_control_plane.auth import issue_token

    settings = Settings(
        database_url=TEST_DATABASE_URL,
        enabled_backends="cheap",
        auth_required=True,
    )

    async for client, _ in make_gateway(settings, [spec], principals=principals):
        token = issue_token(settings, "t", tenant_id="t")
        response = await client.post(
            "/v1/chat/completions",
            json={"model": "dropped-model", "messages": [{"role": "user", "content": "hi"}]},
            headers={"authorization": f"Bearer {token}"},
        )
        assert response.status_code == 404
        assert "dropped-model" in response.json()["error"]["message"]
        # and it names what is actually available, so the caller can act
        assert "served-model" in response.json()["error"]["message"]
        assert stub.call_count == 0
