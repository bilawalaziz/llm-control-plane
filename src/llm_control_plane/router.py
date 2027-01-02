"""Backend selection.

Routing is hand-rolled rather than delegated to OPA or Casbin. An off-the-shelf
policy engine would turn the interesting part of this -- what the gateway does
when a backend is unhealthy, slow, or not allowed for this tenant -- into a
configuration exercise, and hide the judgement being made.

Selection is a filter followed by an ordering:

1. **Filter.** Drop anything the principal is not allowed to use, and anything
   whose breaker is open. This is a fail-closed step: a principal with no
   allow-list gets nothing.
2. **Order.** Apply the tenant's routing policy over what is left. ``cheapest``
   uses the modelled rate card, ``fastest`` uses each backend's *observed*
   rolling p95 rather than a static guess, ``quality`` uses the configured
   capability weight.

The result is an ordered list, not a single choice, so failover walks the list
instead of re-running selection and picking the same dead backend again.
"""

from __future__ import annotations

import logging
import statistics
import time
from collections import deque
from enum import StrEnum

from .breaker import CircuitBreaker
from .config import BackendSpec
from .cost import rate_for

log = logging.getLogger(__name__)


class RoutingPolicy(StrEnum):
    CHEAPEST = "cheapest"
    FASTEST = "fastest"
    QUALITY = "quality"

    @classmethod
    def parse(cls, raw: str | None, default: RoutingPolicy) -> RoutingPolicy:
        if not raw:
            return default
        try:
            return cls(raw.lower())
        except ValueError:
            return default


class BackendHealth:
    """Rolling latency window and liveness for one backend.

    p95 comes from a bounded window of recent observations rather than a
    lifetime average, because the number the router needs is "how is this
    backend behaving *now*", and a lifetime average of a backend that was fast
    for an hour and has been broken for a minute is a lie by arithmetic.
    """

    def __init__(self, name: str, window: int = 200) -> None:
        self.name = name
        self._latencies: deque[float] = deque(maxlen=window)
        self.alive = True
        self.last_probe_ok: float | None = None
        # Monotonic, unlike `samples`, which stops growing the moment the window
        # is full. The load shedder needs to distinguish "this p95 is current"
        # from "this p95 is the last thing we saw before traffic stopped", and
        # a saturating count cannot tell it. See shed.ShedController.
        self.observations = 0

    def observe(self, seconds: float) -> None:
        self._latencies.append(seconds)
        self.observations += 1

    def forget(self) -> None:
        """Drop the window; `observations` keeps counting."""
        self._latencies.clear()

    @property
    def samples(self) -> int:
        return len(self._latencies)

    def p95(self) -> float | None:
        """None means "no evidence yet" -- which is different from "fast"."""
        if len(self._latencies) < 5:
            return None
        ordered = sorted(self._latencies)
        index = min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))
        return ordered[index]

    def mean(self) -> float | None:
        if not self._latencies:
            return None
        return statistics.fmean(self._latencies)


class Router:
    def __init__(
        self,
        backends: list[BackendSpec],
        breakers: dict[str, CircuitBreaker],
        health: dict[str, BackendHealth],
        default_policy: RoutingPolicy = RoutingPolicy.CHEAPEST,
    ) -> None:
        self.backends = backends
        self.breakers = breakers
        self.health = health
        self.default_policy = default_policy
        # model -> every backend serving it, not just one. Two backends serving
        # the same model is the ordinary replica topology and the most common
        # failover shape there is; a dict keyed by model would silently keep the
        # last one declared and route every request for that model to it, with
        # the other replica never receiving traffic and never being failed over
        # to. That failure is invisible in a healthy fleet.
        self._by_model: dict[str, list[BackendSpec]] = {}
        for spec in backends:
            self._by_model.setdefault(spec.model, []).append(spec)
        self._by_name = {b.name: b for b in backends}

    # -- selection ------------------------------------------------------------

    def serves(self, model: str) -> bool:
        """Does any configured backend serve this model?

        Separate from entitlement on purpose: "no backend serves it" and "you may
        not use it" are different answers and deserve different status codes.
        """
        return model in self._by_model

    def candidates(
        self,
        requested_model: str,
        allowed_models: tuple[str, ...],
        policy: RoutingPolicy,
    ) -> tuple[list[BackendSpec], str]:
        """Ordered failover list plus the rule that produced it."""
        # An explicit, allowed model is honoured: a caller asking for a specific
        # model is making a correctness statement, not a preference. Other
        # backends stay in the list behind it as failover targets only if the
        # caller is allowed them too.
        if requested_model in self._by_model and requested_model in allowed_models:
            # Every replica of the requested model comes first, in policy order
            # among themselves, so failover stays on the model that was asked
            # for as long as any replica of it is up. Only then does it fall
            # back to a different model, which is a bigger change than the
            # caller asked for and should be the last resort.
            primaries = self._order(list(self._by_model[requested_model]), policy)
            primary_names = {b.name for b in primaries}
            rest = [b for b in self._allowed(allowed_models) if b.name not in primary_names]
            ordered = primaries + self._order(rest, policy)
            return self._drop_open(ordered), f"explicit-model:{requested_model}"

        pool = self._allowed(allowed_models)
        return self._drop_open(self._order(pool, policy)), f"policy:{policy.value}"

    def _allowed(self, allowed_models: tuple[str, ...]) -> list[BackendSpec]:
        return [b for b in self.backends if b.model in allowed_models]

    def _drop_open(self, ordered: list[BackendSpec]) -> list[BackendSpec]:
        return [b for b in ordered if self.breakers[b.name].allows_request()]

    def _order(self, pool: list[BackendSpec], policy: RoutingPolicy) -> list[BackendSpec]:
        if policy is RoutingPolicy.CHEAPEST:
            return sorted(pool, key=self._modelled_unit_cost)
        if policy is RoutingPolicy.QUALITY:
            return sorted(pool, key=lambda b: -b.quality)
        return sorted(pool, key=self._observed_p95)

    @staticmethod
    def _modelled_unit_cost(spec: BackendSpec) -> float:
        rate = rate_for(spec.model)
        # A blended figure weighted towards output, which dominates chat spend.
        return rate.usd_per_1k_input * 0.25 + rate.usd_per_1k_output * 0.75

    def _observed_p95(self, spec: BackendSpec) -> float:
        observed = self.health[spec.name].p95()
        if observed is not None:
            return observed
        # No evidence yet. Sort unmeasured backends *after* measured ones rather
        # than treating "unknown" as "zero latency" -- optimism about an
        # unmeasured backend is how all the traffic ends up on the worst one.
        return float("inf")

    # -- observation ----------------------------------------------------------

    def observe(self, backend: str, seconds: float) -> None:
        self.health[backend].observe(seconds)

    def snapshot(self) -> list[dict]:
        out = []
        for spec in self.backends:
            health = self.health[spec.name]
            out.append(
                {
                    "backend": spec.name,
                    "model": spec.model,
                    "tier": spec.tier,
                    "breaker": self.breakers[spec.name].state.value,
                    "p95_s": health.p95(),
                    "mean_s": health.mean(),
                    "samples": health.samples,
                    "alive": health.alive,
                    "last_probe_ok": health.last_probe_ok,
                }
            )
        return out


async def probe_backends(
    clients: dict[str, object], backends: list[BackendSpec], health: dict[str, BackendHealth]
) -> None:
    """One round of liveness probes. Cheap endpoint, short timeout."""
    import httpx

    for spec in backends:
        client = clients.get(spec.name)
        if client is None:
            continue
        try:
            response = await client.get("/api/tags", timeout=3.0)  # type: ignore[attr-defined]
            ok = response.status_code < 500
        except httpx.HTTPError:
            ok = False
        health[spec.name].alive = ok
        if ok:
            health[spec.name].last_probe_ok = time.time()
