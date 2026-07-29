"""Request orchestration.

One place that knows the order of the stages and that every terminal path --
success, denial, upstream failure -- writes exactly one decision-log row.
Scattering that responsibility across route handlers is how audit logs end up
with holes in exactly the cases you needed them for.
"""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator
from pathlib import Path

import httpx

from .auth import Authenticator
from .config import BackendSpec, Settings
from .cost import usd_cost
from .db import Database, DecisionRecord
from .errors import BadRequest, GatewayError, PolicyDenied, UpstreamFailure
from .hashing import request_hash
from .metrics import (
    POLICY_DENIALS,
    REQUEST_LATENCY,
    ROUTED,
    STAGE_LATENCY,
    TTFT,
    UPSTREAM_ERRORS,
    UPSTREAM_LATENCY,
    USD_SPEND,
)
from .principals import Principal, PrincipalStore
from .upstream import StreamOutcome, build_client, complete_chat, stream_chat

log = logging.getLogger(__name__)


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

    async def stop(self) -> None:
        for client in self._clients.values():
            await client.aclose()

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

    # -- lifecycle ------------------------------------------------------------

    def begin(self, trace_id: str, payload: dict) -> DecisionRecord:
        return DecisionRecord(
            trace_id=trace_id,
            model=str(payload.get("model") or ""),
            request_hash=request_hash(payload),
        )

    async def finish(self, record: DecisionRecord, started: float) -> None:
        """Close out the request: totals, metrics, exactly one decision-log row."""
        record.latency_ms = (time.perf_counter() - started) * 1000.0
        record.usd_cost = usd_cost(record.model, record.tokens_in, record.tokens_out)
        REQUEST_LATENCY.labels(
            backend=record.backend or "none", outcome=record.decision
        ).observe(record.latency_ms / 1000.0)
        if record.ttft_ms is not None:
            TTFT.labels(backend=record.backend or "none").observe(record.ttft_ms / 1000.0)
        if record.usd_cost:
            USD_SPEND.labels(tenant=record.tenant_id, model=record.model).inc(record.usd_cost)
        self.db.enqueue(record)

    # -- the request itself ---------------------------------------------------

    async def run_stream(
        self, spec: BackendSpec, payload: dict, record: DecisionRecord,
        *, forward_usage: bool, started: float, headers: dict[str, str],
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
            await self.finish(record, started)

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
