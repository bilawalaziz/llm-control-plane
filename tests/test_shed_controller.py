"""The load shedder's decision to serve a different model than was asked for.

Three properties carry this feature, and none of them is "it sheds when p95 is
high".

**It cannot arm without evidence.** The gate reads a machine-graded report and
compares the *upper bound* of its interval, so an under-powered measurement
fails. Measuring less must never make shedding easier to turn on.

**It cannot oscillate.** Shedding removes the load that caused it, so a single
threshold flaps at the request rate and every caller near the boundary gets a
coin flip.

**It cannot latch forever.** The fix for the second property creates this one: a
backend with no traffic produces no observations, so its p95 freezes above the
low watermark and never comes back.
"""

from __future__ import annotations

import json

import pytest

from llm_control_plane.router import BackendHealth
from llm_control_plane.shed import (
    QualityEvidence,
    ShedController,
    ShedReason,
    check_evidence,
)

PAIR = ("phi3:mini", "llama3.2:1b")


def _evidence(**kwargs) -> QualityEvidence:
    base = {
        "expensive_model": PAIR[0],
        "cheap_model": PAIR[1],
        "n": 115,
        "delta": 0.04,
        "delta_ci95_high": 0.08,
        "cheaper_per_answer": True,
        "faster_per_answer": True,
        "generated_at": "2026-08-01T00:00:00+00:00",
    }
    base.update(kwargs)
    return QualityEvidence(**base)


def _controller(**kwargs) -> ShedController:
    base = {
        "latency_high_s": 2.0,
        "latency_low_s": 1.0,
        "spend_high": 0.9,
        "spend_low": 0.75,
        "forget": lambda _: None,
    }
    base.update(kwargs)
    return ShedController(**base)


# -- the gate ----------------------------------------------------------------


def test_no_report_means_no_shedding():
    """The default state of a fresh checkout, and it must not be permissive."""
    armed, why = check_evidence(None, *PAIR, 0.10)
    assert armed is False
    assert "no quality report" in why


def test_a_report_for_a_different_pair_does_not_count():
    """Swapping the shed target must invalidate the measurement.

    Otherwise one run against two small models licenses shedding to anything,
    which is the whole gate defeated by an environment variable.
    """
    armed, why = check_evidence(_evidence(), "phi3:mini", "qwen3.5:0.8b", 0.10)
    assert armed is False
    assert "not phi3:mini -> qwen3.5:0.8b" in why


def test_the_upper_bound_is_gated_not_the_point_estimate():
    """A wide interval fails even when the point estimate looks fine.

    This is the property that makes a small eval set self-correcting: it cannot
    pass the gate on a flattering average, because the width it earned is the
    number being compared.
    """
    underpowered = _evidence(n=12, delta=0.03, delta_ci95_high=0.29)
    armed, why = check_evidence(underpowered, *PAIR, 0.10)

    assert armed is False
    assert "+0.290" in why and "n=12" in why


def test_a_measured_delta_inside_tolerance_arms():
    armed, why = check_evidence(_evidence(), *PAIR, 0.10)
    assert armed is True
    assert "within" in why


def test_a_cheaper_model_that_costs_more_per_answer_is_refused():
    """Measured on this host, and the reason the configured pair changed.

    qwen3.5:0.8b is cheaper per 1000 tokens and spends 133 of them thinking
    before answering "Paris". Shedding to it raises spend and latency at once
    while the rate card reports a saving, so quality alone is not enough to arm.
    """
    armed, why = check_evidence(_evidence(cheaper_per_answer=False), *PAIR, 0.10)

    assert armed is False
    assert "relocate spend" in why


def test_a_malformed_report_is_a_refusal_not_a_crash(tmp_path):
    broken = tmp_path / "shed_quality.json"
    broken.write_text("{not json")
    assert QualityEvidence.load(broken) is None

    partial = tmp_path / "partial.json"
    partial.write_text(json.dumps({"expensive_model": "a"}))
    assert QualityEvidence.load(partial) is None

    assert QualityEvidence.load(tmp_path / "absent.json") is None


# -- watermarks --------------------------------------------------------------


def test_equal_watermarks_are_rejected_at_construction():
    """A single threshold is the oscillating configuration, so it is not one.

    Refusing here rather than at the first request: this is a static
    misconfiguration and the only way to notice it at runtime is the flapping
    it produces.
    """
    with pytest.raises(ValueError, match="strictly below"):
        _controller(latency_high_s=2.0, latency_low_s=2.0)
    with pytest.raises(ValueError, match="strictly below"):
        _controller(spend_high=0.9, spend_low=0.95)


def test_no_evidence_is_not_a_reason_to_shed():
    """An unmeasured backend is not slow, and it is not fast either."""
    shedder = _controller()

    assert shedder.pressure("mid", None, samples=0, observations=0) is None
    assert shedder.pressure("mid", 9.9, samples=2, observations=2) is None, (
        "shed on a p95 built from two samples"
    )


def test_pressure_latches_on_the_high_watermark_and_holds_past_it():
    shedder = _controller()

    assert shedder.pressure("mid", 0.5, 50, 50) is None
    assert shedder.pressure("mid", 2.4, 50, 60) is ShedReason.LATENCY
    # Between the watermarks: still shedding. This is the whole point — the
    # value fell *because* traffic moved away.
    assert shedder.pressure("mid", 1.5, 50, 70) is ShedReason.LATENCY
    assert shedder.is_shedding("mid") is True


def test_it_stops_only_below_the_low_watermark():
    shedder = _controller()
    shedder.pressure("mid", 2.4, 50, 10)

    assert shedder.pressure("mid", 1.01, 50, 20) is ShedReason.LATENCY
    assert shedder.pressure("mid", 0.9, 50, 30) is None
    assert shedder.is_shedding("mid") is False


def test_a_single_threshold_would_have_flapped():
    """The property the two watermarks buy, stated as the sequence that breaks.

    A p95 crossing back and forth over one threshold — which is what shedding
    itself causes — would alternate the answer on every request. With the low
    watermark it does not change at all.
    """
    shedder = _controller()
    shedder.pressure("mid", 2.5, 50, 1)

    wobble = [2.1, 1.9, 2.05, 1.8, 1.95, 2.2]
    answers = {shedder.pressure("mid", value, 50, 10 + i) for i, value in enumerate(wobble)}

    assert answers == {ShedReason.LATENCY}, "the latch flapped inside the band"


# -- the trap the latch creates ----------------------------------------------


class _SlowThenQuiet:
    """A controller reading a real latency window, already shedding at t=1000."""

    def __init__(self) -> None:
        self.health = BackendHealth("mid")
        self.shedder = _controller(forget=lambda _: self.health.forget())
        self.finish(200, 6.7)
        assert self.passed(1, now=1000.0) == 0

    def finish(self, count: int, seconds: float) -> None:
        for _ in range(count):
            self.health.observe(seconds)

    def passed(self, count: int, now: float, tenant: str | None = None) -> int:
        """How many of `count` requests reach the backend rather than being shed."""
        health = self.health
        return sum(
            self.shedder.pressure(
                "mid", health.p95(), health.samples, health.observations, tenant, now
            )
            is None
            for _ in range(count)
        )


def test_a_recovered_backend_gets_its_traffic_back_after_one_trial():
    """Judged on the trial alone: 200 old slow latencies would outvote it for an hour."""
    rig = _SlowThenQuiet()
    assert rig.passed(10, now=1020.0) == 0
    assert rig.passed(10, now=1031.0) == 5
    assert rig.shedder.is_shedding("mid") is True

    rig.finish(5, 0.5)
    assert rig.passed(20, now=1033.0) == 20
    assert rig.shedder.is_shedding("mid") is False


def test_a_backend_that_is_still_slow_sees_only_the_trial():
    rig = _SlowThenQuiet()
    for now in (1031.0, 1070.0, 1110.0):
        assert rig.passed(50, now=now) == 5
        rig.finish(5, 6.7)
        assert rig.passed(50, now=now + 7) == 0


def test_a_trial_that_produces_no_latency_is_followed_by_another():
    """Failures are never observed, so a trial of them ends in silence."""
    rig = _SlowThenQuiet()
    assert rig.passed(10, now=1031.0) == 5
    assert rig.passed(10, now=1050.0) == 0
    assert rig.passed(10, now=1062.0) == 5


def test_an_unfinished_trial_is_topped_up():
    """Cache hits use places without a latency; starting over could never finish."""
    rig = _SlowThenQuiet()
    rig.passed(10, now=1031.0)
    rig.finish(3, 0.5)
    assert rig.passed(10, now=1032.0) == 0
    assert rig.passed(10, now=1063.0) == 2
    rig.finish(2, 0.5)
    assert rig.passed(10, now=1064.0) == 10


def test_a_request_shed_for_spend_does_not_use_a_trial_place():
    rig = _SlowThenQuiet()
    rig.shedder.observe_quota("acme", used_usd=95.0, limit_usd=100.0)
    assert rig.passed(10, now=1031.0, tenant="acme") == 0
    assert rig.passed(10, now=1032.0, tenant="beta") == 5


def test_a_busy_backend_is_never_released_by_the_timer():
    """The release is for silence, not for time.

    A backend that is still being measured and still slow must keep shedding
    however long it has been doing it.
    """
    shedder = _controller(recovery_after_s=30.0)
    shedder.pressure("mid", 2.4, 50, 100, now=1000.0)

    for tick in range(1, 20):
        reason = shedder.pressure("mid", 2.4, 50, 100 + tick, now=1000.0 + tick * 10)

    assert reason is ShedReason.LATENCY
    assert shedder.is_shedding("mid") is True


# -- spend -------------------------------------------------------------------


def test_spend_pressure_needs_a_ceiling_to_be_near():
    """An unlimited tenant is not at 0% of its quota; it has no quota.

    Recording it as 0.0 would be harmless here and wrong on the ops page, and
    the same mistake in the other direction — treating 'unknown' as 'near the
    ceiling' — would shed every first request in the process.
    """
    shedder = _controller()
    shedder.observe_quota("unlimited", used_usd=500.0, limit_usd=0.0)

    assert shedder.quota_fraction("unlimited") is None
    assert shedder.pressure("mid", 0.1, 50, 50, tenant_id="unlimited") is None
    assert shedder.pressure("mid", 0.1, 50, 50, tenant_id="never-seen") is None


def test_a_tenant_near_its_ceiling_is_shed_rather_than_refused_later():
    shedder = _controller()
    shedder.observe_quota("acme", used_usd=9.5, limit_usd=10.0)

    assert shedder.pressure("mid", 0.1, 50, 50, tenant_id="acme") is ShedReason.SPEND


def test_spend_pressure_is_per_tenant():
    """One tenant's ceiling must not downgrade another tenant's answers."""
    shedder = _controller()
    shedder.observe_quota("acme", used_usd=9.5, limit_usd=10.0)
    shedder.observe_quota("beta", used_usd=1.0, limit_usd=10.0)

    assert shedder.pressure("mid", 0.1, 50, 50, tenant_id="acme") is ShedReason.SPEND
    assert shedder.pressure("mid", 0.1, 50, 50, tenant_id="beta") is None


def test_both_reasons_are_reported_when_both_hold():
    """The decision log answers "why was this downgraded", and sometimes it is both.

    Collapsing to one would make the ops view attribute a spend-driven downgrade
    to a latency incident, or the reverse.
    """
    shedder = _controller()
    shedder.observe_quota("acme", used_usd=9.9, limit_usd=10.0)

    assert shedder.pressure("mid", 3.0, 50, 50, tenant_id="acme") is ShedReason.BOTH
