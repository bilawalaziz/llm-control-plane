"""FastAPI application.

The gateway is OpenAI-compatible on the wire: same path, same request body, same
SSE framing, same error envelope. That is the point of a gateway -- if callers
have to change their SDK, adoption is a migration project rather than a base URL
change.
"""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    Response,
    StreamingResponse,
)
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from . import admin, api_docs
from .admin import AdminDenied, AdminError, AdminReloadFailed, AdminUnavailable
from .admin_page import PAGE as ADMIN_PAGE
from .config import BackendSpec, Settings, get_settings
from .db import Database, new_trace_id
from .errors import (
    AuthError,
    BadRequest,
    GatewayError,
    PolicyDenied,
    QuotaExceeded,
    RateLimited,
    RequestTooLarge,
    TenantAtCapacity,
)
from .ops import BreakerRow, OpsReader, SubjectRow
from .ops_page import PAGE as OPS_PAGE
from .ops_page import TENANT_PAGE as OPS_TENANT_PAGE
from .principals import ANONYMOUS, PrincipalStore
from .ratelimit import RateDecision
from .service import CacheLookup, GatewayService

log = logging.getLogger(__name__)

TRACE_HEADER = "x-trace-id"
# Whether this answer came from the cache. Stated on the response rather than
# left to be inferred from latency, because a caller measuring the gateway needs
# to be able to separate the two populations.
#
# Three values, not two: 'miss', 'hit' and 'semantic'. A semantic hit is not the
# same promise as an exact one -- it is the answer to a question somebody judged
# equivalent, and at the measured threshold roughly one in twenty of those
# judgements is wrong on an adversarial set. A caller that cannot tell the two
# apart cannot decide when to distrust an answer, so the distinction is on the
# wire rather than in a metric only the operator can see.
CACHE_HEADER = "x-lcp-cache"
SIMILARITY_HEADER = "x-lcp-cache-similarity"
# Present only when this answer came from a cheaper model than the one asked
# for, naming both ends of the substitution and why it happened. Same reasoning
# as the cache header above and a stronger case for it: a caller comparing two
# answers from "the same model" has to be able to find out that they were not.
SHED_HEADER = "x-lcp-shed"
SHED_REASON_HEADER = "x-lcp-shed-reason"
# The caller's consent to be answered by a cheaper model when it named one.
# Opt-in rather than opt-out: a caller that has not heard of this feature has
# not agreed to it.
DOWNGRADE_HEADER = "x-lcp-allow-downgrade"
_TRUTHY = {"1", "true", "yes", "on"}


class TraceMiddleware:
    """Accept an inbound trace id or mint one; always return it.

    Written as raw ASGI rather than with ``@app.middleware("http")`` on purpose.
    Starlette's ``BaseHTTPMiddleware`` runs the downstream app inside a task it
    owns and cancels that task once the response is finished. For a
    ``StreamingResponse`` whose generator still has cleanup to do -- here,
    finalising the decision-log row -- that cancellation lands in the middle of
    the cleanup. Raw ASGI middleware adds no task boundary and no cancellation.
    """

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        inbound = dict(scope.get("headers") or [])
        raw = inbound.get(TRACE_HEADER.encode())
        trace_id = raw.decode() if raw else new_trace_id()
        scope.setdefault("state", {})["trace_id"] = trace_id
        header = (TRACE_HEADER.encode(), trace_id.encode())

        async def send_with_trace(message):
            if message["type"] == "http.response.start":
                headers = [
                    (k, v)
                    for k, v in message.get("headers", [])
                    if k.lower() != TRACE_HEADER.encode()
                ]
                headers.append(header)
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_trace)


def _quota_headers(admission) -> dict[str, str]:
    """Tell every caller where it stands, not only the one being refused."""
    if admission is None:
        return {}
    return admission.quota.headers()


def _shed_headers(record) -> dict[str, str]:
    """Absent unless a substitution happened. A downgrade is never silent."""
    if not record.shed_from:
        return {}
    return {
        SHED_HEADER: f"{record.shed_from}->{record.model}",
        SHED_REASON_HEADER: record.shed_reason or "",
    }


def _allows_downgrade(headers) -> bool:
    return (headers.get(DOWNGRADE_HEADER) or "").strip().lower() in _TRUTHY


def _decision_for(exc: GatewayError) -> str:
    """Map a refusal onto the decision-log vocabulary.

    Every deliberate refusal needs its own word. Falling through to ``error``
    records a decision the gateway made on purpose as a fault it suffered, and
    the two are answered differently three days later: one is a limit doing its
    job, the other is an incident. ``TenantAtCapacity`` did exactly that until
    this branch existed, which made a working concurrency cap indistinguishable
    from a broken gateway in the only place the difference is recorded.
    """
    if isinstance(exc, AuthError):
        return "deny_auth"
    if isinstance(exc, PolicyDenied):
        return "deny_policy"
    if isinstance(exc, QuotaExceeded):
        return "deny_quota"
    if isinstance(exc, TenantAtCapacity):
        return "deny_concurrency"
    if isinstance(exc, RateLimited):
        return "deny_rate"
    if isinstance(exc, RequestTooLarge | BadRequest):
        return "deny_invalid"
    return "error"


def create_app(
    settings: Settings | None = None,
    backends: list[BackendSpec] | None = None,
    principals: PrincipalStore | None = None,
) -> FastAPI:
    """``backends`` and ``principals`` override configured state; tests use both."""
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        database = Database(settings.database_url)
        await database.connect()
        service = GatewayService(settings, database, backends=backends, principals=principals)
        await service.start()
        app.state.settings = settings
        app.state.db = database
        app.state.service = service
        app.state.ops = OpsReader(database)
        log.info(
            "gateway ready: backends=%s",
            ",".join(f"{b.name}({b.model})" for b in service.backends),
        )
        try:
            yield
        finally:
            await service.stop()
            await database.close()

    app = FastAPI(
        title="llm-control-plane",
        version="0.1.0",
        description=api_docs.API_DESCRIPTION,
        lifespan=lifespan,
    )

    app.add_middleware(TraceMiddleware)

    @app.exception_handler(GatewayError)
    async def gateway_error_handler(request: Request, exc: GatewayError):
        return JSONResponse(
            status_code=exc.status_code,
            content=exc.to_openai_error(),
            headers=exc.headers,
        )

    @app.get(
        "/healthz",
        summary=api_docs.HEALTHZ_SUMMARY,
        description=api_docs.HEALTHZ_DESCRIPTION,
    )
    async def healthz() -> dict:
        return {"status": "ok"}

    @app.get(
        "/metrics",
        summary=api_docs.METRICS_SUMMARY,
        description=api_docs.METRICS_DESCRIPTION,
        response_class=Response,
    )
    async def metrics() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    if settings.ops_dashboard_enabled:
        # Registered only when enabled, rather than always-present and guarded
        # inside the handler. A route that exists and returns 404 is still a
        # route: it shows up in the OpenAPI schema and tells an unauthenticated
        # prober exactly what this deployment could be made to expose.
        _register_ops(app, settings)

    if settings.admin_enabled:
        # Separately gated from the ops page, and for a stronger reason than
        # symmetry: reading every tenant's spend and rewriting every tenant's
        # entitlements are not the same risk, and an operator who wants the first
        # should not have to accept the second to get it.
        _register_admin(app, settings)

    # The body is read as a raw Request, so there is no model for FastAPI to
    # generate a schema from and the published operation was a POST with no body,
    # no examples and no headers. The description is written by hand instead; see
    # api_docs for why the passthrough is not given a model.
    @app.post(
        "/v1/chat/completions",
        summary=api_docs.CHAT_SUMMARY,
        description=api_docs.CHAT_DESCRIPTION,
        openapi_extra=api_docs.CHAT_COMPLETIONS,
    )
    async def chat_completions(request: Request):
        import time

        started = time.perf_counter()
        service: GatewayService = request.app.state.service
        trace_id: str = request.state.trace_id

        raw = await request.body()
        try:
            if len(raw) > settings.max_request_bytes:
                raise RequestTooLarge(f"request body exceeds {settings.max_request_bytes} bytes")
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                raise BadRequest("request body must be a JSON object")
        except json.JSONDecodeError as exc:
            raise BadRequest(f"invalid JSON: {exc.msg}") from exc

        record = service.begin(trace_id, payload)

        # Auth before validation: an unauthenticated caller should not be able
        # to learn anything about the gateway's request schema by probing it,
        # and should not reach any code that touches an upstream.
        # Every pre-dispatch stage is inside one guard, not just auth. A stage
        # left outside it can refuse a request without a decision-log row behind
        # it -- and a refusal is the exact request you are later asked to
        # explain, so it is the worst one to have no record of.
        # Bound before the guard: auth, policy and model-availability all raise
        # before the cache stage runs, and the handler below reads it.
        lookup = CacheLookup(None, None)
        principal = ANONYMOUS
        rate = RateDecision(True, 0.0, 0.0, 0.0, 0)
        try:
            principal = service.authenticate(request.headers.get("authorization"), record)
            # The first thing after identity and before anything expensive. See
            # GatewayService.check_rate for why both edges are deliberate.
            rate = await service.check_rate(principal, record)
            service.validate(payload)
            candidates = service.select_candidates(
                payload,
                principal,
                record,
                allow_downgrade=_allows_downgrade(request.headers),
            )
            lookup = await service.lookup_cache(principal, record, payload)
            cached = lookup.hit
            admission = None
            if cached is None:
                # Admission reserves against the *first* candidate's rate. If
                # failover moves the request to a different tier the settlement
                # path reconciles the difference against the real usage, so the
                # reserved amount is a ceiling rather than a prediction either
                # way. A cache hit skips this entirely — see lookup_cache.
                admission = await service.admit(payload, principal, candidates[0], record)
                # After admission, before dispatch. See acquire_slot.
                await service.acquire_slot(principal, record)
        except GatewayError as exc:
            record.decision = _decision_for(exc)
            record.status_code = exc.status_code
            record.error = exc.message
            # A refusal after the cache stage still owes the single-flight lock
            # back. Quota is the common case: without this, one over-budget
            # request holds the key for the whole lock TTL and every waiter
            # behind it sits out its full budget for an answer nobody is
            # producing.
            if lookup.lock is not None:
                await service.cache.release(principal.tenant_id, record.request_hash, lookup.lock)
            await service.release_slot(principal, record)
            await service.finish(record, started)
            raise

        wants_stream = bool(payload.get("stream"))
        forward_usage = bool((payload.get("stream_options") or {}).get("include_usage"))

        if cached is not None:
            # Replayed in whichever shape the caller asked for. An exact hit is
            # not a different kind of response, it is the same response sooner --
            # but a semantic hit is a different promise, and says so.
            cache_headers = {CACHE_HEADER: "semantic" if lookup.kind == "semantic" else "hit"}
            if lookup.similarity is not None:
                cache_headers[SIMILARITY_HEADER] = f"{lookup.similarity:.4f}"
            await service.release_slot(principal, record)
            await service.finish(record, started, principal, None)
            if wants_stream:
                return StreamingResponse(
                    iter(list(cached.as_sse(include_usage=forward_usage))),
                    media_type="text/event-stream",
                    headers={
                        TRACE_HEADER: trace_id,
                        "cache-control": "no-cache",
                        "x-accel-buffering": "no",
                        **cache_headers,
                        **rate.headers(),
                    },
                )
            return JSONResponse(
                cached.as_completion_body(request_id=f"chatcmpl-{trace_id}"),
                headers={TRACE_HEADER: trace_id, **cache_headers, **rate.headers()},
            )
        # Propagated upstream so a backend that also traces can be correlated
        # with the gateway's own decision-log row.
        upstream_headers = {TRACE_HEADER: trace_id}

        if wants_stream:
            return StreamingResponse(
                service.run_stream(
                    candidates,
                    payload,
                    record,
                    forward_usage=forward_usage,
                    started=started,
                    headers=upstream_headers,
                    principal=principal,
                    admission=admission,
                    lock=lookup.lock,
                    vector=lookup.vector,
                ),
                media_type="text/event-stream",
                headers={
                    TRACE_HEADER: trace_id,
                    "cache-control": "no-cache",
                    "x-accel-buffering": "no",  # nginx would otherwise buffer away the TTFT
                    CACHE_HEADER: "miss",
                    **_shed_headers(record),
                    **_quota_headers(admission),
                    **rate.headers(),
                },
            )

        try:
            body = await service.run_complete(
                candidates,
                payload,
                record,
                headers=upstream_headers,
                principal=principal,
                lock=lookup.lock,
                vector=lookup.vector,
            )
        except GatewayError as exc:
            record.decision = "upstream_error"
            record.status_code = exc.status_code
            record.error = exc.message
            await service.release_slot(principal, record)
            await service.finish(record, started, principal, admission)
            raise
        await service.release_slot(principal, record)
        await service.finish(record, started, principal, admission)
        return JSONResponse(
            content=body,
            headers={
                TRACE_HEADER: trace_id,
                CACHE_HEADER: "miss",
                **_shed_headers(record),
                **_quota_headers(admission),
                **rate.headers(),
            },
        )

    return app


def _register_ops(app: FastAPI, settings: Settings) -> None:
    """The operator surface: one page and the JSON it polls.

    **This shows every tenant's spend and volume in one table**, which is the
    cross-tenant view the rest of the gateway exists to prevent. It carries no
    authentication of its own -- the tenant JWTs this gateway understands
    identify callers, not operators, and inventing an operator identity here
    would be a second auth system with exactly one user. Bind it somewhere
    callers cannot reach, or put it behind whatever already fronts ops traffic.
    """

    @app.get("/ops", response_class=HTMLResponse, include_in_schema=False)
    async def ops_page() -> HTMLResponse:
        return HTMLResponse(OPS_PAGE)

    @app.get("/ops/api/snapshot", include_in_schema=False)
    async def ops_snapshot(request: Request, window: int | None = None) -> JSONResponse:
        service: GatewayService = request.app.state.service
        reader: OpsReader = request.app.state.ops

        # Breaker state comes from the live objects, never from the log: a row
        # records what was true when it was written, and for a state light that
        # is the difference between an alarm and a souvenir.
        breakers = [
            BreakerRow(
                backend=name,
                state=breaker.state.value,
                failures=breaker.consecutive_failures,
                # Same argument as the state above: shedding is a latch held in
                # the running controller, and the log can only say that requests
                # were shed some time ago, not that they are being shed now.
                shedding=(service.shedder is not None and service.shedder.is_shedding(name)),
            )
            for name, breaker in service.breakers.items()
        ]
        snapshot = await reader.snapshot(
            window_minutes=_window(window, settings.ops_window_minutes),
            quotas=_tenant_quotas(service),
            breakers=breakers,
            dropped_rows=_dropped_rows(),
        )
        return JSONResponse(snapshot.to_dict())

    @app.get("/ops/t/{tenant_id}", response_class=HTMLResponse, include_in_schema=False)
    async def ops_tenant_page(tenant_id: str) -> HTMLResponse:
        return HTMLResponse(OPS_TENANT_PAGE)

    @app.get("/ops/api/tenant/{tenant_id}", include_in_schema=False)
    async def ops_tenant(
        request: Request, tenant_id: str, window: int | None = None
    ) -> JSONResponse:
        """One tenant's traffic and the limits actually being enforced on it.

        An unknown tenant is an empty detail with ``known: false``, not a 404.
        The page has to distinguish a tenant that sent nothing from a tenant that
        does not exist, and a status code cannot carry that difference into a
        panel -- the same reason ``_fetch`` answers with an empty list rather
        than raising.
        """
        service: GatewayService = request.app.state.service
        reader: OpsReader = request.app.state.ops

        detail = await reader.tenant(
            tenant_id,
            window_minutes=_window(window, settings.ops_window_minutes),
            subjects=_tenant_subjects(service, tenant_id),
            quota_usd=_tenant_quotas(service).get(tenant_id),
            in_flight=await _tenant_in_flight(service, tenant_id),
            dropped_rows=_dropped_rows(),
        )
        return JSONResponse(detail.to_dict())


def _register_admin(app: FastAPI, settings: Settings) -> None:
    """Read the rules, ask what a change would do, and make it.

    Three verbs and the middle one is the point. ``validate`` is what separates
    this from a text editor with a Save button: it answers "what would this do to
    who may call what" against the configuration actually running, before
    anything is written.

    **Reads carry no credential; writes require the operator token.** Same split
    as ``_register_ops``, extended rather than contradicted: the JWTs this
    gateway understands identify callers, not operators, so an operator
    credential is a shared secret configured out of band, and the surface still
    belongs somewhere callers cannot reach.

    Registered only when enabled, for the reason ``_register_ops`` gives: a route
    that exists and returns 404 still appears in the schema and still tells an
    unauthenticated prober what this deployment could be made to expose. That
    argument is stronger here -- these routes rewrite entitlements.
    """
    # One writer at a time, per process. Two operators applying at once would
    # interleave a validate against one baseline with a write of another, and the
    # loser's impact table would have described a configuration that never
    # existed. On app.state rather than module scope because the test suite runs
    # several gateways in one process.
    app.state.admin_lock = asyncio.Lock()

    @app.exception_handler(AdminError)
    async def _bad_document(request: Request, exc: AdminError):
        return JSONResponse(status_code=400, content={"error": str(exc)})

    @app.exception_handler(AdminDenied)
    async def _denied(request: Request, exc: AdminDenied):
        return JSONResponse(
            status_code=401,
            content={"error": str(exc)},
            headers={"WWW-Authenticate": "Bearer"},
        )

    @app.exception_handler(AdminUnavailable)
    async def _unavailable(request: Request, exc: AdminUnavailable):
        return JSONResponse(status_code=503, content={"error": str(exc)})

    @app.exception_handler(AdminReloadFailed)
    async def _reload_failed(request: Request, exc: AdminReloadFailed):
        # 500, and the body says what landed. The files are written; only the
        # process is behind. An error that did not say so would be read as "the
        # change did not happen", which is the one wrong conclusion available.
        return JSONResponse(
            status_code=500,
            content={
                "error": (
                    f"the files were written and could not be loaded back: {exc}. "
                    "The previous configuration is still deciding traffic, so the "
                    "tree and this process now disagree."
                ),
                "applied": [item.to_dict() for item in exc.applied],
                "reloaded": False,
            },
        )

    async def _documents(request: Request) -> tuple[str | None, str | None]:
        """The two documents from the request body.

        An omitted key means "leave that file alone", which is not the same as an
        empty string: one is a caller that only edited the policy, the other is a
        caller asking to clear a file.
        """
        raw = await request.body()
        if len(raw) > settings.max_request_bytes:
            raise AdminError(f"request body exceeds {settings.max_request_bytes} bytes")
        try:
            payload = json.loads(raw or b"{}")
        except json.JSONDecodeError as exc:
            raise AdminError(f"request body is not valid JSON: {exc.msg}") from exc
        if not isinstance(payload, dict):
            raise AdminError("request body must be a JSON object")
        documents: list[str | None] = []
        for kind in admin.KINDS:
            value = payload.get(kind)
            if value is not None and not isinstance(value, str):
                raise AdminError(
                    f"'{kind}' must be the document as a string, or omitted to leave it alone"
                )
            documents.append(value)
        return documents[0], documents[1]

    @app.get("/admin", response_class=HTMLResponse, include_in_schema=False)
    async def admin_page() -> HTMLResponse:
        return HTMLResponse(ADMIN_PAGE)

    @app.get("/admin/api/config", include_in_schema=False)
    async def admin_config(request: Request) -> JSONResponse:
        """Both documents as they are on disk, and what this process is running.

        ``writable`` is reported rather than left to be discovered by a 503 on
        apply: a panel that renders an Apply button on a deployment with no
        operator token has invited somebody to find out the hard way.
        """
        service: GatewayService = request.app.state.service
        current = admin.read_current(settings)
        return JSONResponse(
            {
                "files": {kind: current[kind].to_dict() for kind in admin.KINDS},
                "writable": bool(settings.admin_token),
                "models": list(admin.served_models(service)),
                "policy_active": service.policy is not None,
                "rules": len(service.policy.document.rules) if service.policy else 0,
                "principals": len(service.principals.principals),
            }
        )

    @app.get("/admin/api/state", include_in_schema=False)
    async def admin_state(request: Request) -> JSONResponse:
        """The configuration in force, structured — not the files.

        A reader that parsed the files itself would be answering "what does the
        tree say" while believing it had asked "what is being enforced", and
        those differ exactly when it matters. `/admin/api/config` is the files;
        this is what is deciding traffic.
        """
        service: GatewayService = request.app.state.service
        return JSONResponse(
            admin.running_state(service.policy, service.principals, admin.served_models(service))
        )

    @app.post("/admin/api/simulate", include_in_schema=False)
    async def admin_simulate(request: Request) -> JSONResponse:
        """Would this call be permitted? Answered without making it.

        Unauthenticated, like the other reads: it discloses strictly less than
        `/admin/api/state` already does, and it is the question an operator or an
        agent has *before* they have a reason to hold a write credential.
        """
        service: GatewayService = request.app.state.service
        raw = await request.body()
        try:
            payload = json.loads(raw or b"{}")
        except json.JSONDecodeError as exc:
            raise AdminError(f"request body is not valid JSON: {exc.msg}") from exc
        if not isinstance(payload, dict):
            raise AdminError("request body must be a JSON object")
        subject, model = payload.get("subject"), payload.get("model")
        if not isinstance(subject, str) or not subject:
            raise AdminError("'subject' is required and must be a string")
        if not isinstance(model, str) or not model:
            raise AdminError("'model' is required and must be a string")
        on_behalf_of = payload.get("on_behalf_of")
        if on_behalf_of is not None and not isinstance(on_behalf_of, str):
            raise AdminError("'on_behalf_of' must be a string or omitted")

        return JSONResponse(
            admin.simulate(
                settings,
                service.policy,
                service.principals,
                admin.served_models(service),
                subject,
                model,
                on_behalf_of or None,
            ).to_dict()
        )

    @app.post("/admin/api/validate", include_in_schema=False)
    async def admin_validate(request: Request) -> JSONResponse:
        """What this change would do. Writes nothing, and needs no token.

        Unauthenticated for the same reason the reads are: it discloses no more
        than ``/admin/api/config`` already does, and requiring the token here
        would mean an operator could not see the blast radius of a change until
        they had already assembled the credential to make it.
        """
        service: GatewayService = request.app.state.service
        policy_text, principals_text = await _documents(request)
        proposal = admin.propose(
            settings,
            service.policy,
            service.principals,
            admin.served_models(service),
            policy_text=policy_text,
            principals_text=principals_text,
        )
        return JSONResponse(proposal.to_dict())

    @app.post("/admin/api/apply", include_in_schema=False)
    async def admin_apply(request: Request) -> JSONResponse:
        """Write the changed documents and reload from what was written."""
        service: GatewayService = request.app.state.service
        admin.authorise(settings, request.headers.get("authorization"))
        policy_text, principals_text = await _documents(request)
        async with request.app.state.admin_lock:
            proposal, applied = admin.apply(settings, service, policy_text, principals_text)
        log.warning(
            "admin: configuration applied, %d files written, %d decisions changed",
            len(applied),
            len(proposal.decisions),
        )
        return JSONResponse(
            {
                "applied": [item.to_dict() for item in applied],
                "reloaded": True,
                # Echoed back so the panel can show what it just did rather than
                # what it predicted a moment ago against a baseline that has now
                # moved. They are the same table; only one of them happened.
                "proposal": proposal.to_dict(),
            }
        )


def _window(requested: int | None, default: int) -> int:
    """Clamp the caller-supplied window.

    Unbounded would let a query string turn one page load into a full-table
    aggregate, which is a denial of service written in a URL.
    """
    if requested is None:
        return default
    return max(1, min(int(requested), 24 * 60))


def _tenant_quotas(service: GatewayService) -> dict[str, float]:
    """Monthly ceilings per tenant, from the running configuration.

    Several principals can share a tenant and the ledger is per tenant, so the
    ceiling shown is the largest any of its principals carries. Summing them
    would invent headroom the quota counter does not honour.
    """
    quotas: dict[str, float] = {}
    for principal in service.principals.principals.values():
        quota = principal.monthly_usd_quota
        if quota is None or quota == float("inf"):
            continue
        quotas[principal.tenant_id] = max(quotas.get(principal.tenant_id, 0.0), quota)
    return quotas


def _tenant_subjects(service: GatewayService, tenant_id: str) -> list[SubjectRow]:
    """Every credential on this tenant, with the limits that are *enforced*.

    Resolved through ``effective_rate_limit`` and ``effective_in_flight_limit``
    rather than by reading the principal's own fields, because a limit can come
    from the entitlement, from a policy rule or from the service default, and
    those disagree. Showing the configured value where a default is doing the
    work is how a page reports a limit nobody is applying.

    The policy engine is not consulted here: its constraints are per (subject,
    model) and this table is per subject, so a rule that tightens one model's
    ceiling has no single value to show in this column. Per-model resolution is
    what the request path does, and the drill-down does not repeat it.
    """
    rows: list[SubjectRow] = []
    for principal in service.principals.principals.values():
        if principal.tenant_id != tenant_id:
            continue
        rate, burst = service.effective_rate_limit(principal)
        rows.append(
            SubjectRow(
                subject=principal.subject,
                quota_usd=(
                    None
                    if principal.monthly_usd_quota == float("inf")
                    else principal.monthly_usd_quota
                ),
                allowed_models=principal.allowed_models,
                max_output_tokens=principal.max_output_tokens,
                routing_policy=principal.routing_policy,
                max_in_flight=service.effective_in_flight_limit(principal),
                requests_per_second=rate,
                rate_burst=burst,
            )
        )
    return sorted(rows, key=lambda row: row.subject)


async def _tenant_in_flight(service: GatewayService, tenant_id: str) -> int | None:
    """What this tenant is running right now, counted in Redis.

    None when no concurrency limiter is configured -- which is different from
    zero, and the page renders it differently. Read from the store rather than
    from the process's own gauge for the reason `rules/measurement.md` gives:
    the gauge is incremented alongside the writes it describes, and the store is
    where the decision is actually made.
    """
    limiter = getattr(service, "limiter", None)
    if limiter is None:
        return None
    try:
        return await limiter.peek(tenant_id)
    except Exception:  # pragma: no cover - an ops read must not break the page
        log.warning("could not read in-flight for %s", tenant_id, exc_info=True)
        return None


def _dropped_rows() -> int:
    """Decision-log rows the writer could not persist, from the live counter."""
    from .metrics import DECISION_LOG_WRITE_FAILURES

    try:
        return int(DECISION_LOG_WRITE_FAILURES._value.get())
    except Exception:  # pragma: no cover - a metrics internal, not a contract
        return 0
