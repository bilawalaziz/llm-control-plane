"""Error taxonomy.

The distinction that matters is *whose fault it is*, because that decides
whether the circuit breaker counts the event. A 400 from the upstream because a
tenant sent a malformed request says nothing about backend health and must not
trip a breaker for every other tenant.
"""

from __future__ import annotations


class GatewayError(Exception):
    """Base class. ``status_code`` is what the client sees."""

    status_code = 500
    error_type = "gateway_error"

    def __init__(self, message: str, *, headers: dict[str, str] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.headers = headers or {}

    def to_openai_error(self) -> dict:
        return {"error": {"message": self.message, "type": self.error_type}}


class AuthError(GatewayError):
    status_code = 401
    error_type = "invalid_request_error"


class PolicyDenied(GatewayError):
    """Deliberately 403 and not 429: the request is not allowed, not deferred."""

    status_code = 403
    error_type = "permission_error"

    def __init__(self, message: str, *, rule: str, headers: dict[str, str] | None = None) -> None:
        super().__init__(message, headers=headers)
        self.rule = rule


class QuotaExceeded(GatewayError):
    status_code = 429
    error_type = "rate_limit_error"


class RequestTooLarge(GatewayError):
    status_code = 413
    error_type = "invalid_request_error"


class BadRequest(GatewayError):
    status_code = 400
    error_type = "invalid_request_error"


class UpstreamFailure(GatewayError):
    """Upstream fault. Counts against backend health."""

    status_code = 502
    error_type = "api_error"

    def __init__(self, message: str, *, backend: str, kind: str = "error",
                 retry_after: float | None = None) -> None:
        super().__init__(message)
        self.backend = backend
        self.kind = kind
        self.retry_after = retry_after
        # An upstream 429 is surfaced as a 429, not as the default 502.
        #
        # The two say opposite things to a caller. 502 means "the server broke",
        # and a well-behaved client retries it promptly — which is precisely the
        # wrong response to a backend that is out of capacity, and turns one
        # saturated backend into a retry storm. 429 means "slow down", and comes
        # with the interval to wait. Reporting capacity exhaustion as a fault is
        # how a gateway amplifies the incident it exists to contain.
        if kind == "http_429":
            self.status_code = 429
            if retry_after is not None:
                self.headers.setdefault("Retry-After", str(int(retry_after)))


class NoBackendAvailable(GatewayError):
    """Every candidate backend is open-circuit or excluded by policy."""

    status_code = 503
    error_type = "api_error"


class TenantAtCapacity(GatewayError):
    """The tenant holds as many in-flight requests as it is allowed.

    429 with Retry-After, like a quota rejection, but for a different reason and
    on a very different timescale. Quota exhaustion resets at the end of the
    month; this clears as soon as one of the tenant's own requests finishes, so
    the honest Retry-After is seconds rather than weeks.
    """

    status_code = 429
    error_type = "rate_limit_error"


class RateLimited(GatewayError):
    """The tenant is sending faster than its allowed request rate.

    The third 429, and the three are worth keeping apart because the honest
    answer to "when may I try again" is different by orders of magnitude in each
    case. ``QuotaExceeded`` clears at the end of the calendar month.
    ``TenantAtCapacity`` clears as soon as one of the tenant's own in-flight
    requests finishes -- seconds. This one clears in the time it takes a single
    token to refill, which for a tenant at 5 req/s is 200 ms.

    They also bound different resources. Quota bounds spend, capacity bounds the
    tenant's share of the backend queue, and this bounds the tenant's share of
    *the gateway itself* -- the work done before anything reaches a backend.
    """

    status_code = 429
    error_type = "rate_limit_error"


class ModelNotAvailable(GatewayError):
    """A named model that no configured backend serves.

    Deliberately an error rather than a fallback to whatever else the caller is
    entitled to. Naming a model is a correctness statement -- a prompt tuned for
    one model, an eval pinned to it, a cost forecast built on its rate -- and
    quietly answering from a different one produces a plausible response to a
    question nobody asked. The failure would surface much later, as unexplained
    quality drift, with nothing in the response to point at.

    404 rather than 400 to match the OpenAI shape for an unknown model.
    """

    status_code = 404
    error_type = "invalid_request_error"
