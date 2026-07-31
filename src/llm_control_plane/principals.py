"""Principals: who is calling, and what they are entitled to.

The important decision here is the split. **The JWT asserts identity only.**
Quota and model allow-lists are looked up server-side from a store the caller
cannot influence.

Putting ``monthly_usd_quota`` in the token would mean a client holding a valid
token could mint itself a larger budget, and the gateway would have no way to
tell the difference between that and a legitimate upgrade. Entitlement is not
something a bearer token gets to assert about itself.

The store is a JSON file for now. It is deliberately behind a small interface so
that swapping it for a database or a control-plane API later is a change in one
place.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Principal:
    """One authenticated caller."""

    subject: str
    tenant_id: str
    monthly_usd_quota: float
    allowed_models: tuple[str, ...] = ()
    # Per-request ceiling, applied on top of the global cap. A tenant on a small
    # plan should not be able to issue a single enormous generation.
    max_output_tokens: int | None = None
    # How this tenant's traffic is ordered across backends when it does not name
    # a model: cheapest | fastest | quality. None inherits the service default.
    # It is an entitlement, not a request parameter, for the same reason quotas
    # are: a caller must not be able to promote itself to the expensive tier by
    # editing its own request body.
    routing_policy: str | None = None
    # How many requests this tenant may have in flight at once. None means
    # unlimited, which is the current behaviour and is why the measured
    # noisy-neighbour degradation exists. A spend ceiling bounds what a tenant
    # costs; only this bounds how much of a shared queue it can hold.
    max_in_flight: int | None = None
    # How often this tenant may ask, in requests per second, and how much of a
    # burst above that is tolerated. None inherits the service default. An
    # entitlement rather than a request parameter, for the same reason
    # routing_policy is: a caller that could raise its own rate limit by editing
    # its request body does not have a rate limit.
    #
    # Distinct from max_in_flight and not a substitute for it. This bounds how
    # much of the gateway a tenant can occupy; max_in_flight bounds how much of
    # the backend. A tenant refused here never reaches policy, cache or
    # admission at all.
    requests_per_second: float | None = None
    rate_burst: int | None = None
    # Set from the token's `act` claim, never from the store: it is a property
    # of this call ("an agent acting for a user"), not of the identity. The
    # gateway reduces the caller's entitlements to the intersection with this
    # subject's -- see PolicyEngine.attenuate. Delegation only ever subtracts.
    acting_for: str | None = None

    def may_use(self, model: str) -> bool:
        # An empty allow-list means "nothing", not "everything". Policy
        # evaluation fails closed, and an unconfigured principal is the most
        # likely case of a misconfiguration rather than an intended wildcard.
        return model in self.allowed_models

    @property
    def anonymous(self) -> bool:
        return self.subject == "anonymous"


ANONYMOUS = Principal(
    subject="anonymous", tenant_id="anonymous", monthly_usd_quota=0.0, allowed_models=()
)


@dataclass
class PrincipalStore:
    """Server-side entitlement lookup, keyed by JWT subject."""

    principals: dict[str, Principal] = field(default_factory=dict)

    @classmethod
    def from_file(cls, path: str | Path) -> PrincipalStore:
        raw = json.loads(Path(path).read_text())
        return cls.from_dicts(raw)

    @classmethod
    def from_dicts(cls, raw: list[dict]) -> PrincipalStore:
        principals = {}
        for entry in raw:
            principal = Principal(
                subject=entry["subject"],
                tenant_id=entry["tenant_id"],
                monthly_usd_quota=float(entry["monthly_usd_quota"]),
                allowed_models=tuple(entry.get("allowed_models") or ()),
                max_output_tokens=entry.get("max_output_tokens"),
                routing_policy=entry.get("routing_policy"),
                max_in_flight=entry.get("max_in_flight"),
                requests_per_second=entry.get("requests_per_second"),
                rate_burst=entry.get("rate_burst"),
            )
            principals[principal.subject] = principal
        return cls(principals)

    def get(self, subject: str) -> Principal | None:
        return self.principals.get(subject)
