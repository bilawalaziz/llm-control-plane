"""Load shedding: answering from a cheaper model instead of refusing.

Every other admission stage in this gateway either forwards a request or refuses
it. This one does something different and worse: it **serves a different answer
than the one that was asked for**, and returns 200. That puts it in the same
category as the semantic cache — the only two layers here that can be *wrong* —
and it gets the same treatment. It is off by default, it is measured before it
is armed, and it says so in the response.

## The gate

Shedding does not arm because a flag is set. It arms when a machine-graded
quality report exists for the exact pair of models being shed between, the upper
bound of that report's 95% interval sits inside the configured tolerance, and
the cheaper model is measurably cheaper *per answer*. Anything else and the
gateway logs why and routes normally. See ``evals/shed_quality.py``.

The last condition is not decoration. Measured on this host, ``qwen3.5:0.8b`` —
the cheap tier — is a reasoning model that spends 133 tokens thinking before it
says "Paris". It is cheaper per 1000 tokens and dramatically more expensive per
answer, so shedding to it would raise spend and latency at once while the rate
card reported a saving. The rate card cannot see this; only a run can.

## The signals

**Latency**, the trigger the plan asks for: a backend's observed rolling p95.
Real observations, not a static guess, and ``None`` below five samples — "no
evidence" is not "fast", and shedding on a guess is shedding for no reason.

**Spend**: the tenant's quota fraction, remembered from the last admission this
process saw. Deliberately not a fresh read — routing happens before the quota
stage, so a live check would mean an extra Redis round trip on every request, in
order to react a few hundred milliseconds sooner to a number that moves over
hours. A tenant approaching its ceiling is by definition making requests, so the
remembered value is never stale for the tenants it applies to. A tenant this
process has not seen has no value and is never shed on spend.

## Hysteresis, and why it is not optional

Shedding suppresses the signal that caused it. Move traffic off a hot backend
and its p95 falls, which says the pressure is gone, which returns the traffic,
which brings the pressure back. With one threshold that oscillates at the
request rate and every caller near the boundary gets a coin flip. So there are
two: enter at the high watermark, leave only at the low one.

That fixes the flapping and creates a second problem. A backend receiving no
traffic produces no observations, so its rolling p95 *freezes* at whatever it
was when shedding started, and it can never fall below the low watermark. The
latch would be permanent. ``recovery_after_s`` closes it: a backend that has
gone quiet gets a trial. Its old latencies are dropped, a handful of requests go
through while the rest stay shed, and only their latencies decide — the same bet
the circuit breaker's half-open state makes, for the same reason.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

log = logging.getLogger(__name__)


class ShedReason(StrEnum):
    LATENCY = "latency"
    SPEND = "spend"
    BOTH = "latency+spend"


# -- the gate ----------------------------------------------------------------


@dataclass(frozen=True)
class QualityEvidence:
    """What a shed-quality run concluded. Parsed from the report it writes."""

    expensive_model: str
    cheap_model: str
    n: int
    delta: float
    delta_ci95_high: float
    cheaper_per_answer: bool
    faster_per_answer: bool
    generated_at: str

    @classmethod
    def load(cls, path: Path) -> QualityEvidence | None:
        """None for absent or unreadable. Absent evidence is not an error here.

        The caller turns it into a refusal to arm, which is the same outcome and
        a better message than a traceback at startup.
        """
        try:
            raw = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("shed quality report at %s is unreadable: %s", path, exc)
            return None
        try:
            return cls(
                expensive_model=raw["expensive_model"],
                cheap_model=raw["cheap_model"],
                n=int(raw["n"]),
                delta=float(raw["delta"]),
                delta_ci95_high=float(raw["delta_ci95_high"]),
                cheaper_per_answer=bool(raw["cheaper_per_answer"]),
                faster_per_answer=bool(raw["faster_per_answer"]),
                generated_at=str(raw.get("generated_at", "unknown")),
            )
        except (KeyError, TypeError, ValueError) as exc:
            log.warning("shed quality report at %s is malformed: %s", path, exc)
            return None


def check_evidence(
    evidence: QualityEvidence | None, from_model: str, to_model: str, tolerance: float
) -> tuple[bool, str]:
    """May this gateway shed ``from_model`` to ``to_model``? And why not.

    The upper bound of the interval is compared, never the point estimate. A
    120-task run and a 12-task run can report the same delta; only one of them
    has established it, and the difference is exactly the width the bound
    carries. Gating on the point estimate would let an under-powered run arm
    shedding, which inverts the incentive — measuring less would make the
    feature easier to turn on.
    """
    if evidence is None:
        return False, "no quality report; run evals/shed_quality.py --write"
    if (evidence.expensive_model, evidence.cheap_model) != (from_model, to_model):
        return False, (
            f"quality report covers {evidence.expensive_model} -> "
            f"{evidence.cheap_model}, not {from_model} -> {to_model}"
        )
    if not evidence.cheaper_per_answer:
        return False, (
            f"{to_model} is not cheaper per answer than {from_model}; shedding to "
            "it would relocate spend rather than reduce it"
        )
    if evidence.delta_ci95_high > tolerance:
        return False, (
            f"measured quality delta {evidence.delta:+.3f} has a 95% upper bound of "
            f"{evidence.delta_ci95_high:+.3f}, over the {tolerance:+.3f} tolerance "
            f"(n={evidence.n})"
        )
    return True, (
        f"delta {evidence.delta:+.3f} (95% upper {evidence.delta_ci95_high:+.3f}) "
        f"within {tolerance:+.3f}, measured {evidence.generated_at} on n={evidence.n}"
    )


# -- the controller ----------------------------------------------------------


@dataclass
class _Latch:
    """One backend's shedding state, plus what it was watching when it latched."""

    shedding: bool = False
    observations: int = 0
    changed_at: float = 0.0
    trial_places: int = 0


class ShedController:
    """Is this backend under enough pressure to answer from a cheaper one?

    In-process, and deliberately. The alternative is a Redis round trip in the
    routing stage of every request, taken in order to decide whether the system
    is too busy — a check whose cost lands hardest exactly when the answer is
    "yes". With N gateway processes each shedding on its own view, the effective
    fleet threshold is what each process sees locally, which for a shared
    backend is the same signal reached independently rather than a different
    one. It is not a consensus and does not claim to be.
    """

    def __init__(
        self,
        *,
        latency_high_s: float,
        latency_low_s: float,
        spend_high: float,
        spend_low: float,
        forget: Callable[[str], None],
        min_samples: int = 5,
        recovery_after_s: float = 30.0,
    ) -> None:
        if latency_low_s >= latency_high_s:
            raise ValueError(
                "shed latency watermarks must straddle: low must be strictly "
                f"below high, got low={latency_low_s} high={latency_high_s}. "
                "Equal watermarks are a single threshold, which oscillates."
            )
        if spend_low >= spend_high:
            raise ValueError(
                "shed spend watermarks must straddle: low must be strictly below "
                f"high, got low={spend_low} high={spend_high}"
            )
        self.latency_high_s = latency_high_s
        self.latency_low_s = latency_low_s
        self.spend_high = spend_high
        self.spend_low = spend_low
        # Drops a backend's latency window, which this class reads but does not own.
        self.forget = forget
        self.min_samples = min_samples
        self.recovery_after_s = recovery_after_s
        self._backends: dict[str, _Latch] = {}
        self._tenants: dict[str, _Latch] = {}
        self._quota_fraction: dict[str, float] = {}

    # -- what it is told ------------------------------------------------------

    def observe_quota(self, tenant_id: str, used_usd: float, limit_usd: float) -> None:
        """Remember how close a tenant is to its ceiling.

        Called from the admission stage, which already has both numbers and
        already paid for them. A tenant with no ceiling is dropped rather than
        recorded as 0.0: it is not "0% used", it is a tenant the question does
        not apply to, and shedding must never trigger on it.
        """
        if limit_usd <= 0:
            self._quota_fraction.pop(tenant_id, None)
            return
        self._quota_fraction[tenant_id] = used_usd / limit_usd

    def quota_fraction(self, tenant_id: str) -> float | None:
        return self._quota_fraction.get(tenant_id)

    # -- what it decides ------------------------------------------------------

    def pressure(
        self,
        backend: str,
        p95_s: float | None,
        samples: int,
        observations: int,
        tenant_id: str | None = None,
        now: float | None = None,
    ) -> ShedReason | None:
        """The reason to shed, or None. Both reasons are reported when both hold."""
        now = now if now is not None else time.monotonic()
        spend = self._spend_pressure(tenant_id) if tenant_id else False
        # A request shed for spend never reaches the backend, so it must not use
        # up a trial place.
        latency = self._latency_pressure(
            backend, p95_s, samples, observations, now, may_try=not spend
        )
        if latency and spend:
            return ShedReason.BOTH
        if latency:
            return ShedReason.LATENCY
        if spend:
            return ShedReason.SPEND
        return None

    def _latency_pressure(
        self,
        backend: str,
        p95_s: float | None,
        samples: int,
        observations: int,
        now: float,
        may_try: bool,
    ) -> bool:
        latch = self._backends.setdefault(backend, _Latch(changed_at=now))

        if observations != latch.observations:
            latch.observations = observations
            latch.changed_at = now
        elif latch.shedding and now - latch.changed_at >= self.recovery_after_s:
            # Gone quiet while shedding. Its p95 is frozen at the value that
            # caused this, so waiting for the low watermark would wait forever.
            # A window too small to judge is an unfinished trial, and is topped up
            # rather than dropped: a cache hit or a refusal uses a place without
            # producing a latency, and starting over each time might never finish.
            if samples >= self.min_samples:
                self.forget(backend)
                p95_s, samples = None, 0
            latch.trial_places = self.min_samples - samples
            latch.changed_at = now
            log.info(
                "backend %s has been quiet for %.0fs while shed; trying it with up to %d requests",
                backend,
                self.recovery_after_s,
                latch.trial_places,
            )

        # No p95 at all, or too few samples to mean anything. "No evidence" is
        # not "fast" and it is not "slow" either; it is not a reason to change
        # what the router would have done.
        if p95_s is None or samples < self.min_samples:
            if latch.shedding and may_try and latch.trial_places > 0:
                latch.trial_places -= 1
                return False
            return latch.shedding

        if latch.shedding:
            if p95_s <= self.latency_low_s:
                latch.shedding = False
                latch.changed_at = now
                log.info(
                    "backend %s p95 %.3fs at or below the %.3fs watermark; no longer shedding",
                    backend,
                    p95_s,
                    self.latency_low_s,
                )
            return latch.shedding
        if p95_s >= self.latency_high_s:
            latch.shedding = True
            latch.changed_at = now
            log.info(
                "backend %s p95 %.3fs at or above the %.3fs watermark; shedding "
                "to a cheaper backend until it falls below %.3fs",
                backend,
                p95_s,
                self.latency_high_s,
                self.latency_low_s,
            )
        return latch.shedding

    def _spend_pressure(self, tenant_id: str) -> bool:
        fraction = self._quota_fraction.get(tenant_id)
        if fraction is None:
            return False
        latch = self._tenants.setdefault(tenant_id, _Latch())
        if latch.shedding:
            # A month's spend only falls when a reservation is refunded, so this
            # edge is rarely crossed downwards. It is here so a settlement that
            # lands on the boundary cannot flap the latch.
            if fraction <= self.spend_low:
                latch.shedding = False
            return latch.shedding
        if fraction >= self.spend_high:
            latch.shedding = True
            log.info(
                "tenant %s is at %.1f%% of its quota; shedding to a cheaper "
                "backend rather than waiting to refuse it at the ceiling",
                tenant_id,
                fraction * 100,
            )
        return latch.shedding

    def is_shedding(self, backend: str) -> bool:
        """Latch state, for the ops surface. Does not evaluate anything."""
        latch = self._backends.get(backend)
        return bool(latch and latch.shedding)
