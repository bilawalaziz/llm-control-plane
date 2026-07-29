"""Request orchestration.

One place that knows the order of the stages and that every terminal path --
success, denial, upstream failure -- writes exactly one decision-log row.
Scattering that responsibility across route handlers is how audit logs end up
with holes in exactly the cases you needed them for.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import logging
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import httpx
from redis.asyncio import Redis

from .auth import Authenticator
from .config import BackendSpec, Settings
from .cost import rate_for, usd_cost
from .db import Database, DecisionRecord
from .errors import BadRequest, GatewayError, PolicyDenied, QuotaExceeded, UpstreamFailure
from .estimation import effective_max_tokens, estimate_prompt_tokens
from .hashing import request_hash
from .metrics import (
    POLICY_DENIALS,
    QUOTA_REJECTIONS,
    REQUEST_LATENCY,
    ROUTED,
    STAGE_LATENCY,
    TOKEN_ESTIMATE_ERROR,
    TTFT,
    UNPRICED_REQUESTS,
    UPSTREAM_ERRORS,
    UPSTREAM_LATENCY,
    USD_SPEND,
)
from .principals import Principal, PrincipalStore
from .quota import QuotaDecision, QuotaLedger
from .upstream import StreamOutcome, build_client, complete_chat, stream_chat

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Admission:
    """What pre-flight admission reserved, so settlement can undo it."""

    reserved_usd: float
    est_tokens_in: int
    max_tokens: int
    quota: QuotaDecision


class GatewayService:
    """Owns the upstream clients and the request lifecycle."""

    def __init__(
        self, settings: Settings, database: Database,
        backends: list[BackendSpec] | None = None,
        principals: PrincipalStore | None = None,
    ) -> None:
        self.settings = settings
        self.db = database
        self.backends: list[BackendSpec] = backends or settings.active_backends()
        self._clients: dict[str, httpx.AsyncClient] = {}
        self.redis: Redis | None = None
        self.quota: QuotaLedger | None = None
        self._settlements: asyncio.Queue = asyncio.Queue(maxsize=50_000)
        self._settlement_worker: asyncio.Task | None = None
        self.principals = principals or load_principals(settings)
        self.authenticator = Authenticator(settings, self.principals)
        # Used only when auth is disabled for a measurement run. It is allowed
        # every configured model so that turning auth off does not accidentally
        # also turn routing off, and it carries a name that will be obvious in
        # the decision log if it ever appears in a real deployment.
        self.dev_principal = Principal(
            subject="auth-disabled", tenant_id="auth-disabled",
            monthly_usd_quota=float("inf"),
            allowed_models=tuple(b.model for b in self.backends),
        )
        if not settings.auth_required:
            log.warning(
                "AUTH IS DISABLED (LCP_AUTH_REQUIRED=false). Every request will be "
                "attributed to the 'auth-disabled' principal. This is for baseline "
                "measurement only."
            )

    async def start(self) -> None:
        for spec in self.backends:
            self._clients[spec.name] = build_client(spec)
            if rate_for(spec.model).hosted_equivalent == "<none>":
                # Not fatal, but it must not be quiet: an unpriced model has a
                # modelled cost of zero, so every request to it reserves zero
                # and passes any quota check. That is a configuration gap, not
                # a free tier.
                log.warning(
                    "backend %s serves model %r which has no rate-card entry. Its "
                    "modelled cost is zero, so it will not consume tenant quota. "
                    "Add it to cost.RATE_CARD.",
                    spec.name, spec.model,
                )
        self.redis = Redis.from_url(self.settings.redis_url, decode_responses=True)
        await self.redis.ping()
        self.quota = QuotaLedger(self.redis)
        self._settlement_worker = asyncio.create_task(
            self._drain_settlements(), name="quota-settlement"
        )

    async def stop(self) -> None:
        if self._settlement_worker is not None:
            await self._settlements.put(None)
            with contextlib.suppress(asyncio.CancelledError):
                await self._settlement_worker
        for client in self._clients.values():
            await client.aclose()
        if self.redis is not None:
            await self.redis.aclose()

    def client_for(self, spec: BackendSpec) -> httpx.AsyncClient:
        return self._clients[spec.name]

    # -- validation -----------------------------------------------------------

    def validate(self, payload: dict) -> None:
        if not isinstance(payload, dict):
            raise BadRequest("request body must be a JSON object")
        messages = payload.get("messages")
        if not isinstance(messages, list) or not messages:
            raise BadRequest("'messages' must be a non-empty array")
        for message in messages:
            if not isinstance(message, dict) or "role" not in message:
                raise BadRequest("each message needs a 'role'")

    # -- auth -----------------------------------------------------------------

    def authenticate(self, authorization: str | None, record: DecisionRecord) -> Principal:
        stage_started = time.perf_counter()
        try:
            if not self.settings.auth_required:
                principal = self.dev_principal
            else:
                principal = self.authenticator.authenticate(authorization)
        finally:
            STAGE_LATENCY.labels(stage="auth").observe(time.perf_counter() - stage_started)
        record.principal = principal.subject
        record.tenant_id = principal.tenant_id
        return principal

    def select_backend(
        self, payload: dict, principal: Principal, record: DecisionRecord
    ) -> BackendSpec:
        """Step 2/3 have one backend. Step 5 replaces this with the router."""
        stage_started = time.perf_counter()
        try:
            model = str(payload.get("model") or "")
            if not principal.may_use(model):
                # Fail closed. An empty allow-list denies; it does not wildcard.
                POLICY_DENIALS.labels(rule="allowed_models").inc()
                raise PolicyDenied(
                    f"principal is not permitted to use model '{model}'",
                    rule="allowed_models",
                )
            record.matched_rule = "single-backend"
            return self.backends[0]
        finally:
            STAGE_LATENCY.labels(stage="policy").observe(time.perf_counter() - stage_started)

    # -- admission control ----------------------------------------------------

    async def admit(
        self, payload: dict, principal: Principal, spec: BackendSpec, record: DecisionRecord
    ) -> Admission:
        """Cap output, estimate the worst-case cost, and reserve it before calling out.

        Mutates ``payload['max_tokens']`` to the effective cap so the upstream
        cannot exceed what was reserved.
        """
        stage_started = time.perf_counter()
        try:
            cap = effective_max_tokens(
                payload.get("max_tokens"),
                self.settings.max_output_tokens_cap,
                principal.max_output_tokens,
            )
            payload["max_tokens"] = cap

            est_tokens_in = estimate_prompt_tokens(
                payload.get("messages") or [], self.settings.estimator_encoding
            )
            # Worst case, deliberately: the estimated prompt plus a full-length
            # generation. Reserving the expected cost instead would let a run of
            # long completions walk past the ceiling before anyone noticed.
            if rate_for(spec.model).hosted_equivalent == "<none>":
                UNPRICED_REQUESTS.labels(model=spec.model).inc()
            worst_case = usd_cost(spec.model, est_tokens_in, cap)
            record.est_tokens_in = est_tokens_in
            record.est_usd_cost = worst_case

            decision = await self.quota.reserve(
                principal.tenant_id, principal.monthly_usd_quota, worst_case
            )
            if not decision.allowed:
                QUOTA_REJECTIONS.labels(reason="monthly_usd").inc()
                headers = dict(decision.headers())
                # Retry-After is the honest answer for a monthly budget: there
                # is no shorter interval after which this will succeed.
                headers["Retry-After"] = str(
                    max(1, int((decision.resets_at - dt.datetime.now(dt.UTC)).total_seconds()))
                )
                raise QuotaExceeded(
                    f"monthly quota of ${decision.limit_usd:.2f} exhausted for tenant "
                    f"'{principal.tenant_id}' (used ${decision.used_usd:.4f})",
                    headers=headers,
                )
            return Admission(
                reserved_usd=worst_case, est_tokens_in=est_tokens_in,
                max_tokens=cap, quota=decision,
            )
        finally:
            STAGE_LATENCY.labels(stage="admission").observe(time.perf_counter() - stage_started)

    def schedule_settlement(
        self, principal: Principal, admission: Admission | None, record: DecisionRecord
    ) -> None:
        """Reconcile the reservation against what the request actually cost.

        Queued rather than awaited, for the same reason the decision-log write
        is: this runs in the streaming generator's teardown, where an await is a
        cancellation point. A settlement lost to CancelledError would silently
        overcharge a tenant for a request that succeeded.

        Runs on every terminal path including failure -- an upstream error that
        produced no tokens must return the whole reservation, or a flapping
        backend quietly eats a tenant's budget.
        """
        if admission is None:
            return
        actual = usd_cost(record.model, record.tokens_in, record.tokens_out)
        delta = actual - admission.reserved_usd

        # The estimate error is the first thing a reviewer will probe, so it is
        # recorded per request rather than argued about.
        if record.tokens_in > 0:
            TOKEN_ESTIMATE_ERROR.observe(
                (admission.est_tokens_in - record.tokens_in) / record.tokens_in
            )

        if abs(delta) < 1e-12:
            return
        try:
            self._settlements.put_nowait((principal.tenant_id, delta))
        except asyncio.QueueFull:
            log.error(
                "settlement queue full; tenant %s keeps a $%.6f reservation",
                principal.tenant_id, admission.reserved_usd,
            )

    async def _drain_settlements(self) -> None:
        while True:
            item = await self._settlements.get()
            if item is None:
                self._settlements.task_done()
                return
            tenant_id, delta = item
            try:
                await self.quota.settle(tenant_id, delta)
            except Exception:
                # Losing a refund overcharges a tenant, which is bad. Failing a
                # request the client already received would be worse.
                log.exception("quota settlement failed for tenant %s", tenant_id)
            self._settlements.task_done()

    async def flush_settlements(self) -> None:
        await self._settlements.join()

    # -- lifecycle ------------------------------------------------------------

    def begin(self, trace_id: str, payload: dict) -> DecisionRecord:
        return DecisionRecord(
            trace_id=trace_id,
            model=str(payload.get("model") or ""),
            request_hash=request_hash(payload),
        )

    async def finish(
        self, record: DecisionRecord, started: float,
        principal: Principal | None = None, admission: Admission | None = None,
    ) -> None:
        """Close out the request: totals, metrics, settlement, one decision row.

        Deliberately performs no awaits of its own. It is called from the
        streaming generator's finally block, where an await is a cancellation
        point.
        """
        record.latency_ms = (time.perf_counter() - started) * 1000.0
        record.usd_cost = usd_cost(record.model, record.tokens_in, record.tokens_out)
        REQUEST_LATENCY.labels(
            backend=record.backend or "none", outcome=record.decision
        ).observe(record.latency_ms / 1000.0)
        if record.ttft_ms is not None:
            TTFT.labels(backend=record.backend or "none").observe(record.ttft_ms / 1000.0)
        if record.usd_cost:
            USD_SPEND.labels(tenant=record.tenant_id, model=record.model).inc(record.usd_cost)
        if principal is not None:
            self.schedule_settlement(principal, admission, record)
        self.db.enqueue(record)

    # -- the request itself ---------------------------------------------------

    async def run_stream(
        self, spec: BackendSpec, payload: dict, record: DecisionRecord,
        *, forward_usage: bool, started: float, headers: dict[str, str],
        principal: Principal, admission: Admission | None,
    ) -> AsyncIterator[bytes]:
        """Proxy a streaming completion, forwarding every chunk as it lands."""
        outcome = StreamOutcome()
        record.backend = spec.name
        ROUTED.labels(backend=spec.name).inc()
        upstream_started = time.perf_counter()
        try:
            async for chunk in stream_chat(
                self.client_for(spec), spec, payload,
                forward_usage=forward_usage, outcome=outcome, headers=headers,
            ):
                yield chunk
            record.decision = "allow"
            record.status_code = 200
        except UpstreamFailure as exc:
            UPSTREAM_ERRORS.labels(backend=spec.name, kind=exc.kind).inc()
            record.decision = "upstream_error"
            record.status_code = exc.status_code
            record.error = exc.message
            # The response has already started; the only honest way to signal a
            # mid-stream failure over SSE is an error event, not a status code.
            yield _sse_error(exc.message)
        finally:
            STAGE_LATENCY.labels(stage="upstream").observe(time.perf_counter() - upstream_started)
            UPSTREAM_LATENCY.labels(backend=spec.name).observe(outcome.total_s)
            if record.decision == "pending":
                # The generator was closed before the stream ended: the client
                # hung up mid-response. That is a distinct outcome from success
                # and from an upstream fault, and it is the one where the token
                # counts are genuinely unknown -- the usage chunk never arrived.
                # Recording it as 'allow' with zero tokens would quietly under-
                # report spend.
                record.decision = "client_disconnect"
                record.status_code = 499
            self._apply_outcome(record, outcome)
            await self.finish(record, started, principal, admission)

    async def run_complete(
        self, spec: BackendSpec, payload: dict, record: DecisionRecord,
        *, headers: dict[str, str],
    ) -> dict:
        outcome = StreamOutcome()
        record.backend = spec.name
        ROUTED.labels(backend=spec.name).inc()
        upstream_started = time.perf_counter()
        try:
            body = await complete_chat(
                self.client_for(spec), spec, payload, outcome=outcome, headers=headers
            )
        except UpstreamFailure as exc:
            UPSTREAM_ERRORS.labels(backend=spec.name, kind=exc.kind).inc()
            self._apply_outcome(record, outcome)
            raise
        finally:
            STAGE_LATENCY.labels(stage="upstream").observe(time.perf_counter() - upstream_started)
            UPSTREAM_LATENCY.labels(backend=spec.name).observe(outcome.total_s)
        record.decision = "allow"
        record.status_code = 200
        self._apply_outcome(record, outcome)
        return body

    @staticmethod
    def _apply_outcome(record: DecisionRecord, outcome: StreamOutcome) -> None:
        record.tokens_in = outcome.tokens_in
        record.tokens_out = outcome.tokens_out
        if outcome.ttft_s is not None:
            record.ttft_ms = outcome.ttft_s * 1000.0


def _sse_error(message: str) -> bytes:
    import json

    payload = {"error": {"message": message, "type": "api_error"}}
    return f"data: {json.dumps(payload, separators=(',', ':'))}\n\ndata: [DONE]\n\n".encode()


__all__ = ["GatewayService", "GatewayError"]


def load_principals(settings: Settings) -> PrincipalStore:
    """Load entitlements from disk, tolerating absence when auth is off."""
    path = Path(settings.principals_file)
    if path.exists():
        store = PrincipalStore.from_file(path)
        log.info("loaded %d principals from %s", len(store.principals), path)
        return store
    if settings.auth_required:
        # Fail closed and loudly. Starting with auth on and no principals would
        # reject every request, which is safe but baffling to debug at 3am.
        raise RuntimeError(
            f"auth is required but no principals file was found at {path}. "
            "Point LCP_PRINCIPALS_FILE at one, or set LCP_AUTH_REQUIRED=false "
            "for an unauthenticated measurement run."
        )
    log.warning("no principals file at %s; auth is disabled so continuing", path)
    return PrincipalStore({})
