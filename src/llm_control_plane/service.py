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

from .auth import Authenticator, check_jwt_secret
from .breaker import CircuitBreaker, counts_as_failure
from .cache import CachedResponse, LockOutcome, ResponseCache
from .concurrency import ConcurrencyLimiter
from .config import BackendSpec, Settings
from .cost import rate_for, usd_cost
from .db import Database, DecisionRecord
from .embeddings import EmbeddingClient, render_prompt
from .errors import (
    BadRequest,
    GatewayError,
    ModelNotAvailable,
    NoBackendAvailable,
    PolicyDenied,
    QuotaExceeded,
    RateLimited,
    TenantAtCapacity,
    UpstreamFailure,
)
from .estimation import effective_max_tokens, estimate_prompt_tokens, warm_encoding
from .hashing import request_hash, variant_hash
from .metrics import (
    ALL_BACKENDS_OPEN,
    ANSWERLESS_RESPONSES,
    CACHE_COST_AVOIDED,
    FAILOVER_EXHAUSTED,
    FAILOVERS,
    MODEL_NOT_AVAILABLE,
    POLICY_DENIALS,
    QUOTA_REJECTIONS,
    REQUEST_LATENCY,
    ROUTED,
    SEMANTIC_EVENTS,
    SEMANTIC_SIMILARITY,
    SHED_EVENTS,
    SHEDDING_BACKENDS,
    STAGE_LATENCY,
    TOKEN_ESTIMATE_ERROR,
    TTFT,
    UNPRICED_REQUESTS,
    UPSTREAM_ERRORS,
    UPSTREAM_LATENCY,
    USD_SPEND,
)
from .policy import Constraints, PolicyEngine, PolicyError
from .principals import Principal, PrincipalStore
from .quota import QuotaDecision, QuotaLedger
from .ratelimit import RateDecision, RateLimiter
from .router import BackendHealth, Router, RoutingPolicy
from .semantic import SemanticIndex
from .shed import QualityEvidence, ShedController, check_evidence
from .upstream import StreamOutcome, build_client, complete_chat, stream_chat

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class CacheLookup:
    """The outcome of the cache stage.

    Carries the lock as well as the answer because whoever misses *and* wins the
    lock owes a release, and the release has to happen wherever the request
    ends -- which is not where the lookup happened.

    ``vector`` rides along for the same reason: a miss has already paid for the
    embedding, and the store at the end of the request needs it. Embedding the
    prompt a second time would double the one cost this layer actually has.
    """

    hit: CachedResponse | None
    lock: str | None
    vector: list[float] | None = None
    # 'exact' | 'semantic'. None on a miss.
    kind: str | None = None
    similarity: float | None = None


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
        self,
        settings: Settings,
        database: Database,
        backends: list[BackendSpec] | None = None,
        principals: PrincipalStore | None = None,
    ) -> None:
        self.settings = settings
        self.db = database
        self.backends: list[BackendSpec] = backends or settings.active_backends()
        # One breaker and one latency window per backend, owned here and shared
        # with the router. The router reads them to order and filter; the
        # dispatch path writes them from real outcomes. Keeping a single
        # instance each means the thing making the decision and the thing seeing
        # the result cannot drift apart.
        self.breakers: dict[str, CircuitBreaker] = {
            spec.name: CircuitBreaker(spec.name) for spec in self.backends
        }
        self.health: dict[str, BackendHealth] = {
            spec.name: BackendHealth(spec.name) for spec in self.backends
        }
        self.default_routing_policy = RoutingPolicy.parse(
            settings.routing_policy, RoutingPolicy.CHEAPEST
        )
        self.router = Router(self.backends, self.breakers, self.health, self.default_routing_policy)
        self._clients: dict[str, httpx.AsyncClient] = {}
        self.redis: Redis | None = None
        self.quota: QuotaLedger | None = None
        self.cache: ResponseCache | None = None
        self.embedder: EmbeddingClient | None = None
        self.index: SemanticIndex | None = None
        # Prompts currently generating, for coalescing onto a near one. None
        # unless semantic_coalesce_enabled; see start().
        self.inflight: SemanticIndex | None = None
        self.limiter: ConcurrencyLimiter | None = None
        self.rate_limiter: RateLimiter | None = None
        # Both None until _start_shedding decides the evidence supports arming.
        # `shed_pair` being None is the load-bearing state: every shed decision
        # reads it first, so a gateway that could not verify the measurement
        # simply routes normally.
        self.shedder: ShedController | None = None
        self.shed_pair: tuple[str, str] | None = None
        # Work handed off to tasks of our own so the streaming teardown can
        # perform no awaits. See schedule_store.
        self._pending_teardown: set[asyncio.Task] = set()
        self._settlements: asyncio.Queue = asyncio.Queue(maxsize=50_000)
        self._settlement_worker: asyncio.Task | None = None
        check_jwt_secret(settings)
        self.principals = principals or load_principals(settings)
        self.policy = load_policy(settings)
        self.authenticator = Authenticator(settings, self.principals)
        # Used only when auth is disabled for a measurement run. It is allowed
        # every configured model so that turning auth off does not accidentally
        # also turn routing off, and it carries a name that will be obvious in
        # the decision log if it ever appears in a real deployment.
        self.dev_principal = Principal(
            subject="auth-disabled",
            tenant_id="auth-disabled",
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
                    spec.name,
                    spec.model,
                )
        self._warn_about_unservable_grants()
        # Before the first caller rather than during it: the encoding is fetched
        # over the network on first use and cached under /tmp. See warm_encoding.
        warm_encoding(self.settings.estimator_encoding)
        self.redis = Redis.from_url(self.settings.redis_url, decode_responses=True)
        await self.redis.ping()
        self.quota = QuotaLedger(self.redis)
        self.cache = ResponseCache(
            self.redis,
            ttl_seconds=self.settings.cache_ttl_seconds,
            scope=self.settings.cache_scope,
            enabled=self.settings.cache_enabled,
            single_flight=self.settings.cache_single_flight,
            lock_ttl_seconds=self.settings.cache_lock_ttl_seconds,
            wait_seconds=self.settings.cache_wait_seconds,
        )
        self.limiter = ConcurrencyLimiter(
            self.redis, ttl_seconds=self.settings.inflight_ttl_seconds
        )
        self.rate_limiter = RateLimiter(self.redis, ttl_seconds=self.settings.ratelimit_ttl_seconds)
        await self._start_semantic()
        self._start_shedding()
        self._settlement_worker = asyncio.create_task(
            self._drain_settlements(), name="quota-settlement"
        )

    async def _start_semantic(self) -> None:
        """Bring up the semantic layer, or refuse to and say why.

        **The canary gates the feature.** Every other dependency in this gateway
        fails towards "less service": no Redis means no cache, no limiter means
        no isolation. This one fails towards *wrong answers* -- an embedding
        backend that cannot tell two prompts apart makes them the same key, and
        the cache then serves one's answer for the other with a 200 and nothing
        to say so. So it is checked at startup and the layer stays off if the
        check does not pass. Fail closed, for the same reason policy evaluation
        does.

        Refusing is not an outage: the exact-match cache and everything else
        carry on. The gateway is simply not allowed to guess.
        """
        if not self.settings.semantic_cache_enabled:
            return
        if not self.settings.cache_enabled:
            # The semantic layer stores nothing of its own -- it maps a vector to
            # a request hash and the answer comes from the exact-match cache. On
            # its own it is a lookup that can only ever miss.
            log.error(
                "LCP_SEMANTIC_CACHE_ENABLED is set but LCP_CACHE_ENABLED is not. "
                "The semantic index resolves to answers held by the exact-match "
                "cache, so it can never hit. Semantic layer stays off."
            )
            return

        embedder = EmbeddingClient(
            self.settings.embedding_endpoint,
            self.settings.embedding_model,
            timeout_s=self.settings.embedding_timeout_s,
            prefix=self.settings.embedding_prefix,
        )
        if not await embedder.warm():
            log.error(
                "embedding model %r is not answering at %s; semantic layer stays off",
                self.settings.embedding_model,
                self.settings.embedding_endpoint,
            )
            await embedder.aclose()
            return

        ok, similarity = await embedder.self_check()
        if not ok:
            log.error(
                "EMBEDDING CANARY FAILED (similarity %s). This backend cannot "
                "distinguish %r from %r, so a semantic cache on it would serve one "
                "answer for the other at any threshold. Semantic layer stays OFF. "
                "The usual cause is a tokeniser that drops capitalised tokens; see "
                "embeddings.py.",
                similarity,
                EmbeddingClient.CANARY_A,
                EmbeddingClient.CANARY_B,
            )
            SEMANTIC_EVENTS.labels(event="canary_failed").inc()
            await embedder.aclose()
            return

        self.embedder = embedder
        self.index = SemanticIndex(
            self.redis,
            scope=self.settings.cache_scope,
            ttl_seconds=self.settings.cache_ttl_seconds,
            max_entries=self.settings.semantic_max_entries,
        )
        if self.settings.semantic_coalesce_enabled:
            # A second partition holding prompts that are *generating*, not ones
            # that have been answered. Same class, same scoping, same threshold
            # -- deliberately, because it is the same judgement about the same
            # vectors, and a second notion of "close enough" would be a second
            # thing to measure.
            #
            # Its TTL is the single-flight lock's, not the cache's: an entry is
            # only useful while its leader is still generating. A generation
            # outlives its entry rather than the entry outliving the process.
            self.inflight = SemanticIndex(
                self.redis,
                prefix="lcp:inflight-semantic",
                scope=self.settings.cache_scope,
                ttl_seconds=max(int(self.settings.cache_lock_ttl_seconds), 1),
                max_entries=self.settings.semantic_max_entries,
            )
            log.info(
                "semantic coalescing on: a request may be served an answer being "
                "generated for a prompt >= %.3f similar to it",
                self.settings.semantic_threshold,
            )
        log.info(
            "semantic cache on: model=%s threshold=%.3f max_entries=%d (canary similarity %.4f)",
            self.settings.embedding_model,
            self.settings.semantic_threshold,
            self.settings.semantic_max_entries,
            similarity,
        )

    def _start_shedding(self) -> None:
        """Arm load shedding, or refuse to and say exactly why.

        The same shape as the semantic canary above and for the same reason:
        both layers can serve an answer other than the one that was asked for,
        so neither is allowed to switch on because a flag was set.

        The difference is where the evidence comes from. The canary can probe
        its own dependency at startup; answer quality cannot be probed in a
        second, so the evidence is a committed report from an offline run and
        this checks that it exists, covers the models actually configured, and
        clears the tolerance. **The report decides which pair may be shed** --
        there is no setting for it, because a setting would let an operator
        redirect shedding at a model nobody measured.
        """
        if not self.settings.shed_enabled:
            return

        report = Path(self.settings.shed_quality_report)
        evidence = QualityEvidence.load(report)
        if evidence is None:
            log.warning(
                "LCP_SHED_ENABLED is set but there is no usable quality report at "
                "%s. Shedding stays OFF. Run: python -m evals.shed_quality --write",
                report,
            )
            return

        served = {spec.model for spec in self.backends}
        pair = (evidence.expensive_model, evidence.cheap_model)
        if not served.issuperset(pair):
            log.warning(
                "quality report covers %s -> %s, but this gateway serves %s. "
                "Shedding stays OFF -- measure the models that are configured.",
                pair[0],
                pair[1],
                ", ".join(sorted(served)),
            )
            return

        armed, why = check_evidence(
            evidence, pair[0], pair[1], self.settings.shed_max_quality_delta
        )
        if not armed:
            log.warning("load shedding stays OFF: %s", why)
            return

        self.shedder = ShedController(
            latency_high_s=self.settings.shed_latency_high_s,
            latency_low_s=self.settings.shed_latency_low_s,
            spend_high=self.settings.shed_spend_high,
            spend_low=self.settings.shed_spend_low,
            forget=lambda backend: self.health[backend].forget(),
            recovery_after_s=self.settings.shed_recovery_seconds,
        )
        self.shed_pair = pair
        log.info(
            "load shedding ON: %s -> %s under pressure (%s). Latency watermarks "
            "%.1fs/%.1fs, spend watermarks %.0f%%/%.0f%%, consent %s.",
            pair[0],
            pair[1],
            why,
            self.settings.shed_latency_high_s,
            self.settings.shed_latency_low_s,
            self.settings.shed_spend_high * 100,
            self.settings.shed_spend_low * 100,
            "required" if self.settings.shed_require_consent else "not required",
        )

    async def stop(self) -> None:
        await self.flush_teardown()
        if self._settlement_worker is not None:
            await self._settlements.put(None)
            with contextlib.suppress(asyncio.CancelledError):
                await self._settlement_worker
        for client in self._clients.values():
            await client.aclose()
        if self.embedder is not None:
            await self.embedder.aclose()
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

    def entitlements(
        self, principal: Principal, record: DecisionRecord
    ) -> tuple[tuple[str, ...], Constraints]:
        """Which models this principal may use, and under what ceilings.

        One place with two sources. With a policy file, the declarative rules
        decide and the per-principal ``allowed_models`` is ignored — two
        overlapping sources of truth for the same question is how a caller ends
        up permitted by one and denied by the other depending on which code path
        asked. Without one, the legacy allow-list is used unchanged.

        **Evaluation failure denies**, and is the only exception handler in this
        gateway that turns a fault into a refusal rather than a degradation. A
        policy engine that throws is a policy engine whose answer you do not
        have, and "I could not determine whether you are allowed" is not a reason
        to proceed.
        """
        if self.policy is None:
            # Legacy path, and delegation still attenuates here. Applying it
            # only under the policy engine would mean turning policy *off*
            # silently widened a delegated agent to its own full allow-list.
            allowed = principal.allowed_models
            ceiling = Constraints()
            if principal.acting_for:
                delegator = self.principals.get(principal.acting_for)
                if delegator is None:
                    raise PolicyDenied(
                        "delegator is not a known principal", rule="unknown-delegator"
                    )
                allowed = tuple(m for m in allowed if m in delegator.allowed_models)
                ceiling = Constraints(
                    max_output_tokens=delegator.max_output_tokens,
                    max_in_flight=delegator.max_in_flight,
                )
                record.matched_rule = f"legacy-allow-list|via:{principal.acting_for}"
            return allowed, ceiling

        served = tuple(dict.fromkeys(spec.model for spec in self.backends))
        try:
            permitted: list[str] = []
            constraints = Constraints()
            first_rule: str | None = None
            for model in served:
                decision = self.policy.evaluate_delegated(
                    principal.subject,
                    principal.tenant_id,
                    model,
                    principal.acting_for,
                )
                if not decision.allowed:
                    continue
                permitted.append(model)
                constraints = constraints.tighten(decision.constraints)
                first_rule = first_rule or decision.rule_id
        except Exception as exc:
            log.exception("policy evaluation failed for %s; denying", principal.subject)
            POLICY_DENIALS.labels(rule="evaluation-error").inc()
            raise PolicyDenied("policy could not be evaluated", rule="evaluation-error") from exc

        if not permitted:
            # Name the rule that produced the refusal even when it is the
            # absence of one. A denial nobody can attribute is one nobody can
            # act on.
            record.matched_rule = self.policy.evaluate_delegated(
                principal.subject,
                principal.tenant_id,
                served[0] if served else "",
                principal.acting_for,
            ).rule_id
        else:
            record.matched_rule = first_rule
        record.policy_max_output_tokens = constraints.max_output_tokens
        record.policy_max_in_flight = constraints.max_in_flight
        return tuple(permitted), constraints

    def select_candidates(
        self,
        payload: dict,
        principal: Principal,
        record: DecisionRecord,
        *,
        allow_downgrade: bool = False,
    ) -> list[BackendSpec]:
        """Ordered failover list for this request.

        Returns a list rather than one backend so that failover walks it instead
        of re-running selection and picking the same dead backend again.
        """
        stage_started = time.perf_counter()
        try:
            model = str(payload.get("model") or "")
            # What this principal may use, according to the policy engine if one
            # is configured and the per-principal allow-list if not. Either way
            # the answer is a list of model names, so the router below is
            # unchanged by which source produced it.
            allowed, constraints = self.entitlements(principal, record)

            # A named model must be permitted. An unnamed one falls through to
            # the tenant's policy ordering over whatever it *is* allowed, which
            # is empty for a principal with no allow-list — fail closed either
            # way, no wildcard.
            if model and model not in allowed:
                rule = record.matched_rule or "allowed_models"
                POLICY_DENIALS.labels(rule=rule).inc()
                raise PolicyDenied(
                    f"principal is not permitted to use model '{model}'",
                    rule=rule,
                )
            # Entitled to it, but nothing serves it. Without this the request
            # falls through to the policy ordering and is answered by whatever
            # else the caller may use -- a different model, silently, with
            # nothing in the response to say so.
            if model and not self.router.serves(model):
                MODEL_NOT_AVAILABLE.labels(model=model).inc()
                raise ModelNotAvailable(
                    f"model '{model}' is not served by any configured backend; "
                    f"available: {', '.join(sorted({b.model for b in self.backends}))}"
                )

            policy = RoutingPolicy.parse(
                constraints.routing_policy or principal.routing_policy,
                self.default_routing_policy,
            )
            candidates, rule = self.router.candidates(model, allowed, policy)
            # Two different questions, two columns. matched_rule answers "why was
            # this permitted"; routing_rule answers "why this backend". Writing
            # the second over the first left the log able to explain the routing
            # and not the authorisation.
            record.routing_rule = rule

            if not candidates:
                # Distinguish "you may use nothing" from "everything you may use
                # is currently broken". The first is a policy answer and stays a
                # 403; the second is a 503 and must not be reported as a denial,
                # or an outage looks like a permissions bug to the caller.
                allowed_any = any(b.model in allowed for b in self.backends)
                if not allowed_any:
                    POLICY_DENIALS.labels(rule="allowed_models").inc()
                    raise PolicyDenied(
                        "principal is not permitted to use any configured model",
                        rule="allowed_models",
                    )
                ALL_BACKENDS_OPEN.inc()
                raise NoBackendAvailable("every backend available to this principal is unavailable")
            return self._maybe_shed(candidates, model, principal, record, allow_downgrade)
        finally:
            STAGE_LATENCY.labels(stage="policy").observe(time.perf_counter() - stage_started)

    def _maybe_shed(
        self,
        candidates: list[BackendSpec],
        requested_model: str,
        principal: Principal,
        record: DecisionRecord,
        allow_downgrade: bool,
    ) -> list[BackendSpec]:
        """Put the cheaper backend first when the expensive one is under pressure.

        Runs after entitlement and after the breaker filter, never before: the
        cheaper model is only a candidate here if the caller was already allowed
        it and it is already healthy. Shedding can reorder this list; it can
        never add to it, so it cannot route a caller somewhere policy would not.

        The displaced backend stays in the list behind the target rather than
        being dropped. If the cheaper one then fails, an expensive answer is a
        better outcome than no answer -- shedding is a preference under
        pressure, not a prohibition.
        """
        if self.shedder is None or self.shed_pair is None:
            return candidates
        head = candidates[0]
        if head.model != self.shed_pair[0]:
            return candidates
        target = next((spec for spec in candidates[1:] if spec.model == self.shed_pair[1]), None)
        if target is None:
            return candidates

        # A request that named its model is making a correctness statement --
        # the router says so where it honours explicit models -- so overriding
        # it needs the caller to have said a downgrade is acceptable. A request
        # that named nothing already delegated the choice.
        if requested_model and self.settings.shed_require_consent and not allow_downgrade:
            return candidates

        health = self.health[head.name]
        reason = self.shedder.pressure(
            head.name,
            health.p95(),
            health.samples,
            health.observations,
            principal.tenant_id,
        )
        SHEDDING_BACKENDS.labels(backend=head.name).set(int(self.shedder.is_shedding(head.name)))
        if reason is None:
            return candidates

        record.shed_from = head.model
        record.shed_reason = reason.value
        # Dispatch sets this too, on every attempt. It is set here as well
        # because a streaming response's headers are built before the generator
        # runs, and `x-lcp-shed` names both ends of the substitution.
        record.model = target.model
        record.routing_rule = f"{record.routing_rule}|shed:{reason.value}"[:128]
        SHED_EVENTS.labels(reason=reason.value, from_model=head.model, to_model=target.model).inc()
        return [target] + [spec for spec in candidates if spec is not target]

    # -- cache ----------------------------------------------------------------

    async def lookup_cache(
        self, principal: Principal, record: DecisionRecord, payload: dict | None = None
    ) -> CacheLookup:
        """Look for a previous answer to this exact request.

        Deliberately placed **after** auth and policy but **before** admission.

        After policy, because serving a cached answer for a model the caller is
        not entitled to would turn the cache into a way around the allow-list —
        a cache that leaks entitlement is worse than no cache.

        Before admission, because a hit performs no inference and so has no
        spend to reserve. Charging quota for it would report a cost that was
        never incurred, and the whole point of the counter next to it is to say
        what the cache *avoided*.

        The consequence is deliberate and worth stating: cached requests are not
        rate-limited by the spend ceiling. They are bounded by the request rate,
        not the budget, because they cost no inference.
        """
        if self.cache is None:
            return CacheLookup(None, None)
        lock: str | None = None
        kind: str | None = None
        vector: list[float] | None = None
        similarity: float | None = None
        stage_started = time.perf_counter()
        try:
            hit = await self.cache.get(principal.tenant_id, record.request_hash)
        finally:
            # Only the lookup goes in stage="cache". The single-flight wait is a
            # separate label on purpose: it can run to seconds, and folding it in
            # would silently inflate the histogram behind the published
            # "cache lookup costs 2.452 ms" figure until that number was false.
            STAGE_LATENCY.labels(stage="cache").observe(time.perf_counter() - stage_started)

        if hit is not None:
            kind = "exact"
        elif payload is not None:
            hit, vector, similarity = await self.lookup_semantic(principal, record, payload)
            if hit is not None:
                kind = "semantic"

        if hit is None and self.cache.single_flight_active:
            wait_started = time.perf_counter()
            try:
                # Before claiming the lock, not after. A request that coalesces
                # onto a neighbour never generates, so it must not be holding a
                # lock of its own while it waits -- every exact duplicate behind
                # it would sit out the lock's TTL for an answer it was never
                # going to produce.
                near = await self._await_near_inflight(principal, record, vector)
                if near is not None:
                    hit, similarity = near
                    kind = "semantic"

                # Miss. Try to become the single caller that goes upstream; if
                # someone else already is, wait briefly for their answer rather
                # than duplicating the work. Either way this returns quickly:
                # the waiter's budget is short and expiring it means calling
                # upstream, not failing.
                if hit is None:
                    outcome, lock = await self.cache.acquire(
                        principal.tenant_id, record.request_hash
                    )
                    if outcome is LockOutcome.FOLLOWER:
                        hit = await self.cache.await_value(principal.tenant_id, record.request_hash)
                        if hit is not None:
                            record.coalesced = True
                    elif outcome is LockOutcome.LEADER and vector is not None:
                        # Publish what this request is about to generate, so a
                        # paraphrase arriving during it can wait rather than
                        # start a second generation of the same thing.
                        await self._announce_inflight(principal, record, vector)
            finally:
                STAGE_LATENCY.labels(stage="cache_wait").observe(time.perf_counter() - wait_started)

        if hit is not None:
            record.cache_hit = True
            record.cache_kind = kind or "exact"
            record.similarity = similarity
            record.backend = hit.backend
            # The model whose answer is being replayed, which is not necessarily
            # the one this request would have reached. Without it a hit on a
            # request that named no model logs an empty model and disappears from
            # the per-model panel.
            record.model = hit.model or record.model
            record.decision = "cache_hit"
            record.status_code = 200
            record.tokens_in = hit.tokens_in
            record.tokens_out = hit.tokens_out
            # usd_cost stays 0: nothing was spent. The modelled amount this hit
            # avoided is a separate counter, because conflating "what this cost"
            # with "what it would have cost" is how a cache appears to generate
            # money rather than save it.
            record.usd_cost = 0.0
        return CacheLookup(hit, lock, vector=vector, kind=kind, similarity=similarity)

    async def _announce_inflight(
        self, principal: Principal, record: DecisionRecord, vector: list[float]
    ) -> None:
        """Record that this request is generating an answer shaped like ``vector``.

        Only the single-flight leader announces. A follower is already waiting on
        someone else's answer and has nothing of its own to offer.

        Never raises: an announcement that fails costs a future coalesce, which
        is the same trade the index write makes.
        """
        if self.inflight is None:
            return
        await self.inflight.add(principal.tenant_id, record.variant, record.request_hash, vector)

    async def _await_near_inflight(
        self, principal: Principal, record: DecisionRecord, vector: list[float] | None
    ) -> tuple[CachedResponse, float] | None:
        """Wait for an answer being generated for a prompt close enough to this one.

        **The window the semantic cache cannot cover.** The index holds prompts
        that have been *answered*; while a leader is still generating there is
        nothing stored, so every paraphrase arriving during that generation
        searches an index that cannot contain the thing it wants and goes
        upstream. Measured before this existed: two concurrent paraphrases, two
        generations.

        The judgement is the semantic cache's, unchanged -- same vectors, same
        threshold, same scoping, and the answer is marked ``semantic`` with its
        similarity recorded, because it *is* one. What differs is only that the
        answer did not exist yet when the decision was made.

        **Best effort, and deliberately not more.** Two paraphrases that arrive
        genuinely simultaneously both find an empty registry and both generate;
        this catches the second one that arrives while the first is working, not
        a dead heat. Closing that would mean holding a lock across the embedding,
        which is the cost this whole layer is trying not to pay twice.

        Returns (answer, similarity), or None to carry on and generate.
        """
        if self.inflight is None or vector is None or self.cache is None:
            return None
        found = await self.inflight.nearest(principal.tenant_id, record.variant, vector)
        if found is None:
            return None
        leader_hash, similarity = found
        if similarity < self.settings.semantic_threshold:
            return None
        if leader_hash == record.request_hash:
            # Our own announcement from an earlier attempt, or an identical
            # request; the exact single-flight path below handles that, and
            # waiting on ourselves would deadlock until the budget expired.
            return None

        answer = await self.cache.await_value(principal.tenant_id, leader_hash)
        if answer is None:
            # The leader failed, was refused, or is slower than the wait budget.
            # await_value watches the lock as well as the value, so this returns
            # as soon as the leader gives up rather than at the deadline.
            SEMANTIC_EVENTS.labels(event="coalesce_missed").inc()
            return None
        SEMANTIC_EVENTS.labels(event="coalesced").inc()
        SEMANTIC_SIMILARITY.labels(outcome="hit").observe(similarity)
        record.coalesced = True
        return answer, similarity

    async def lookup_semantic(
        self, principal: Principal, record: DecisionRecord, payload: dict
    ) -> tuple[CachedResponse | None, list[float] | None, float | None]:
        """Look for an answer to a prompt that *means* the same thing.

        Runs only after an exact miss, and its cost is the honest headline of
        this whole feature: **every exact miss now pays an embedding round trip**
        -- ~25 ms on this host, against a gateway whose entire measured stage
        budget was 4.25 ms. A semantic cache is not a tuning knob. It is an order
        of magnitude more gateway per request, bought back only if the hit rate
        is high enough to pay for it.

        Timed under its own stage label. Folding it into ``stage="cache"`` would
        quietly invalidate the published 2.452 ms exact-lookup figure, and the
        split between embedding and searching is exactly what a reader needs to
        know which half is expensive.

        Returns (answer, vector, similarity). The vector is returned even on a
        miss so the store at the end of the request does not embed twice.
        """
        if self.embedder is None or self.index is None:
            return None, None, None

        stage_started = time.perf_counter()
        try:
            text = render_prompt(payload.get("messages") or [])
            vector = await self.embedder.embed(text)
            if vector is None:
                # The embedding backend is down or refused. That is a miss, and
                # it is counted separately: a hit rate of zero caused by an
                # absent embedder looks exactly like a threshold set too high.
                SEMANTIC_EVENTS.labels(event="skipped").inc()
                return None, None, None

            found = await self.index.nearest(principal.tenant_id, record.variant, vector)
            if found is None:
                SEMANTIC_EVENTS.labels(event="miss").inc()
                return None, vector, None

            request_hash, similarity = found
            if similarity < self.settings.semantic_threshold:
                SEMANTIC_EVENTS.labels(event="miss").inc()
                SEMANTIC_SIMILARITY.labels(outcome="miss").observe(similarity)
                return None, vector, None

            # Close enough. The answer itself still comes from the exact-match
            # store, which is what keeps a stale index harmless: it can point at
            # nothing, and pointing at nothing is a miss.
            answer = await self.cache.get(principal.tenant_id, request_hash, count=False)
            if answer is None:
                # The vector outlived its answer. Drop it, or it stays the
                # nearest neighbour for every later lookup and each one pays the
                # full search to find nothing.
                await self.index.forget(principal.tenant_id, record.variant, request_hash)
                SEMANTIC_EVENTS.labels(event="dangling").inc()
                return None, vector, None

            SEMANTIC_EVENTS.labels(event="hit").inc()
            SEMANTIC_SIMILARITY.labels(outcome="hit").observe(similarity)
            CACHE_COST_AVOIDED.inc(answer.usd_avoided)
            return answer, vector, similarity
        finally:
            STAGE_LATENCY.labels(stage="semantic").observe(time.perf_counter() - stage_started)

    async def check_rate(self, principal: Principal, record: DecisionRecord) -> RateDecision:
        """Spend one of the tenant's request tokens, or refuse.

        Called **immediately after auth and before everything else**, and both
        edges of that are the point of the stage.

        It cannot run earlier. A rate limit needs somebody to attribute the
        request to, and the alternatives to a tenant are a global bucket (where
        one tenant's burst starves everyone) or a per-IP one (an identity this
        gateway does not model, and one that a client behind a NAT shares with
        strangers).

        It must run before everything else, because the resource being bounded
        is **the gateway itself**. Under the A4 rejection storm each refused
        request still paid policy, a cache lookup and an admission round trip --
        the ~4 ms the stage histograms attribute to the gateway -- on its way to
        being told no. Placing this after admission would bound the backend for
        a second time and the gateway not at all.

        **It cannot make refusal free, and should not be described as if it
        does.** A refused request still costs a TCP connection, a JWT
        verification and one Redis round trip; that sum is the gateway's
        irreducible per-request cost, and bounding *it* needs something in front
        of this process rather than inside it.
        """
        rate, burst = self.effective_rate_limit(principal)
        if rate is None or self.rate_limiter is None:
            return RateDecision(True, 0.0, 0.0, 0.0, 0)
        stage_started = time.perf_counter()
        try:
            decision = await self.rate_limiter.acquire(principal.tenant_id, rate, burst)
        finally:
            STAGE_LATENCY.labels(stage="ratelimit").observe(time.perf_counter() - stage_started)
        if not decision.allowed:
            raise RateLimited(
                f"tenant '{principal.tenant_id}' is over its rate limit of "
                f"{rate:g} requests/second",
                headers=decision.headers(),
            )
        return decision

    def effective_rate_limit(self, principal: Principal) -> tuple[float | None, int | None]:
        """Per-principal entitlement, else the service default, else unlimited."""
        if principal.requests_per_second is not None:
            return principal.requests_per_second, principal.rate_burst
        configured = self.settings.default_requests_per_second
        if not configured or configured <= 0:
            return None, None
        return configured, self.settings.default_rate_burst

    async def acquire_slot(self, principal: Principal, record: DecisionRecord) -> None:
        """Take an in-flight slot, or refuse.

        After admission, deliberately. A request that is about to be refused for
        budget must not consume a concurrency slot on its way to being refused --
        the slot would be released microseconds later, but under a burst that
        churn is exactly when the counter matters.

        Before dispatch, equally deliberately: the whole point is to bound how
        much of the backend's queue one tenant can hold, and a slot taken after
        the request is already queued bounds nothing.
        """
        limit = self.effective_in_flight_limit(principal, record)
        if limit is None or self.limiter is None:
            return
        if not await self.limiter.acquire(principal.tenant_id, limit):
            raise TenantAtCapacity(
                f"tenant is already running {limit} concurrent requests",
                headers={
                    # Seconds, not the month-end a quota rejection would give:
                    # this clears when one of the tenant's own requests finishes.
                    "Retry-After": "1",
                    "X-Tenant-In-Flight-Limit": str(limit),
                },
            )
        record.held_slot = True

    def effective_in_flight_limit(
        self, principal: Principal, record: DecisionRecord | None = None
    ) -> int | None:
        """The tightest of policy, principal entitlement and service default.

        Tightest rather than first-wins: a policy rule may lower a principal's
        ceiling but must never raise it, which is the same attenuation the
        constraint intersection enforces inside the engine.
        """
        from_policy = record.policy_max_in_flight if record is not None else None
        explicit = _tightest(principal.max_in_flight, from_policy)
        if explicit is not None:
            return explicit
        configured = self.settings.default_max_in_flight
        return configured if configured and configured > 0 else None

    def _warn_about_unservable_grants(self) -> None:
        """Name entitlements that point at models nothing here serves.

        A grant for an absent model is not a security problem -- the request is
        refused, and refusing is the safe direction. It is a *staleness* problem,
        and it is invisible: the entitlement looks deliberate in the file, and
        the only signal is a 404 reaching whichever tenant happens to ask for
        that model. ``config/principals.example.json`` granted ``mistral:latest``
        for however long it has not been a backend, and nothing said so.

        A warning rather than a refusal. Which backends are enabled is a
        deployment choice -- ``LCP_ENABLED_BACKENDS`` deliberately runs two of
        the three declared tiers on this host -- so a grant covering a tier this
        process is not running is a normal way to write one file for several
        deployments.
        """
        served = {spec.model for spec in self.backends}
        for principal in self.principals.principals.values():
            unservable = sorted(set(principal.allowed_models) - served)
            if unservable:
                log.warning(
                    "principal %r is granted %s, which no enabled backend serves "
                    "(serving: %s). Requests naming those models will be refused.",
                    principal.subject,
                    ", ".join(unservable),
                    ", ".join(sorted(served)),
                )

    async def release_slot(self, principal: Principal, record: DecisionRecord) -> None:
        """Give the slot back exactly once, on whichever path the request ends.

        For the non-streaming paths, which return normally rather than through a
        teardown. A streamed request must use ``schedule_release_slot``.
        """
        if not record.held_slot or self.limiter is None:
            return
        record.held_slot = False
        await self.limiter.release(
            principal.tenant_id, self.effective_in_flight_limit(principal, record)
        )

    def schedule_release_slot(self, principal: Principal, record: DecisionRecord) -> None:
        """Return the slot from a task of our own. Performs no awaits.

        Awaiting the release in the streaming generator's ``finally`` made it the
        **first** await in a block that runs while the request scope is being
        torn down. On a client disconnect the scope is already cancelled, so that
        await raised immediately and every statement after it was skipped --
        including ``finish``, which is written to perform no awaits precisely so
        that it can survive a teardown, and which carries the decision row, the
        latency observation and the quota settlement.

        The slot itself came back anyway, and that is the misleading part: the
        DECR reached Redis before the ``CancelledError`` was delivered on
        resumption, exactly as ``cache.put``'s SET did while ``index.add`` never
        ran. The counter therefore looked healthy while the request vanished from
        the log entirely. It is not a guarantee -- a release that first had to
        open a connection would suspend before sending anything -- so the release
        moves off the cancellation path rather than being left to luck.

        The effective limit is resolved **now**, not inside the task: it is read
        from the record, and the record goes on being written to after this
        returns.
        """
        if not record.held_slot or self.limiter is None:
            return
        record.held_slot = False
        limit = self.effective_in_flight_limit(principal, record)
        self._detach(
            self.limiter.release(principal.tenant_id, limit),
            name=f"slot-release-{record.trace_id}",
        )

    def schedule_store(
        self,
        principal: Principal,
        record: DecisionRecord,
        outcome: StreamOutcome,
        lock: str | None = None,
        vector: list[float] | None = None,
    ) -> None:
        """Hand the cache write to a task of our own. Performs no awaits.

        **Measured, not defensive.** A streaming response is finalised in the
        generator's ``finally``, which runs as the request scope is torn down,
        and an ``await`` there is a cancellation point -- the same hazard
        ``finish`` and the decision-log writer already avoid. Awaiting the store
        there had a specific and misleading failure mode:

        * ``cache.put`` issues its Redis SET and is cancelled *on resumption*.
          Redis has already applied the write, so the exact-match cache looked
          completely healthy -- 40 keys for 40 distinct prompts.
        * everything after that await never ran. Across two 4-arm campaigns the
          store counter read **1** against 40 keys, and ``index.add`` -- the next
          statement -- executed **once in ~450 opportunities**. Every semantic
          arm therefore searched a permanently empty index, paid ~32 ms per
          request for the embedding, and returned zero hits.

        A cache whose writes land and whose bookkeeping does not is worse than
        one that fails outright: the layer that depended on it was silently inert
        while every table said the cache was working.

        ``run_complete`` still awaits inline. It returns normally rather than
        through a teardown, so there is no cancellation to dodge and awaiting
        gives the stronger ordering guarantee.
        """
        self._detach(
            self._store_and_release(principal, record, outcome, lock, vector),
            name=f"cache-store-{record.trace_id}",
        )

    def _detach(self, coro, *, name: str) -> None:
        """Run ``coro`` on a task nothing awaits, outliving the request scope.

        The reference is held on purpose: a bare ``create_task`` is only weakly
        referenced by the loop, and work garbage collected mid-flight would
        reproduce the bug this indirection exists to fix, less predictably.
        """
        task = asyncio.create_task(coro, name=name)
        self._pending_teardown.add(task)
        task.add_done_callback(self._pending_teardown.discard)

    async def _store_and_release(
        self,
        principal: Principal,
        record: DecisionRecord,
        outcome: StreamOutcome,
        lock: str | None,
        vector: list[float] | None,
    ) -> None:
        try:
            await self.store_in_cache(principal, record, outcome, lock, vector)
        except Exception:
            # Detached: nobody is awaiting this, so an exception here would
            # otherwise surface only as "Task exception was never retrieved".
            log.exception("cache store failed for trace %s", record.trace_id)

    async def flush_teardown(self) -> None:
        """Wait for detached teardown work. Used by shutdown and by tests."""
        while self._pending_teardown:
            await asyncio.gather(*tuple(self._pending_teardown), return_exceptions=True)

    async def store_in_cache(
        self,
        principal: Principal,
        record: DecisionRecord,
        outcome: StreamOutcome,
        lock: str | None = None,
        vector: list[float] | None = None,
    ) -> None:
        """Store a completed answer, then release the single-flight lock.

        The release happens on every path, including the ones that store
        nothing. Holding the lock after a failed generation would make every
        waiter behind it sit out the full wait budget for an answer that is
        never coming.
        """
        try:
            await self._store(principal, record, outcome, vector)
        finally:
            if self.cache is not None and lock is not None:
                await self.cache.release(principal.tenant_id, record.request_hash, lock)

    async def _store(
        self,
        principal: Principal,
        record: DecisionRecord,
        outcome: StreamOutcome,
        vector: list[float] | None = None,
    ) -> None:
        if self.cache is None or record.backend is None:
            return
        # A truncated or failed generation must never be cached. Serving a
        # length-capped answer to every future caller of the same question would
        # persist one bad outcome indefinitely, and it is invisible downstream:
        # the replayed response looks exactly like a good one.
        if record.decision != "allow" or outcome.finish_reason not in (None, "stop"):
            return
        if not outcome.text:
            return
        # The key holds the model the caller named, so a substitute's answer would
        # be replayed to callers who never agreed to one.
        if record.requested_model and record.model != record.requested_model:
            return
        await self.cache.put(
            principal.tenant_id,
            record.request_hash,
            CachedResponse(
                model=record.model,
                backend=record.backend,
                text=outcome.text,
                tokens_in=outcome.tokens_in,
                tokens_out=outcome.tokens_out,
                finish_reason=outcome.finish_reason or "stop",
                stored_at=time.time(),
            ),
        )
        # The vector goes in only after the answer it points at is stored, and
        # only under the same conditions. An index entry whose answer was never
        # written is a guaranteed dangling match: every future lookup finds it,
        # pays the search, resolves nothing, and drops it again.
        if self.index is not None and vector is not None:
            await self.index.add(principal.tenant_id, record.variant, record.request_hash, vector)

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
            # The policy ceiling is applied alongside the principal's own and
            # the service-wide cap. effective_max_tokens takes the smallest, so
            # a rule can tighten a principal but never widen one.
            cap = effective_max_tokens(
                payload.get("max_tokens"),
                self.settings.max_output_tokens_cap,
                _tightest(principal.max_output_tokens, record.policy_max_output_tokens),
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
            # The shedder's spend signal, taken from a number this stage already
            # has. Routing runs before admission, so the next request from this
            # tenant is the one that acts on it -- see shed.py for why that lag
            # is preferred over a Redis read in the routing stage.
            if self.shedder is not None:
                self.shedder.observe_quota(
                    principal.tenant_id, decision.used_usd, decision.limit_usd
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
                reserved_usd=worst_case,
                est_tokens_in=est_tokens_in,
                max_tokens=cap,
                quota=decision,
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
                principal.tenant_id,
                admission.reserved_usd,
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
        requested = str(payload.get("model") or "") or None
        return DecisionRecord(
            trace_id=trace_id,
            # Seeded from the request so a row finalised before dispatch -- a
            # denial, a cache hit -- still names a model. Dispatch overwrites it
            # with the backend that actually answered.
            model=requested or "",
            requested_model=requested,
            request_hash=request_hash(payload),
            variant=variant_hash(payload),
        )

    async def finish(
        self,
        record: DecisionRecord,
        started: float,
        principal: Principal | None = None,
        admission: Admission | None = None,
    ) -> None:
        """Close out the request: totals, metrics, settlement, one decision row.

        Deliberately performs no awaits of its own. It is called from the
        streaming generator's finally block, where an await is a cancellation
        point.
        """
        record.latency_ms = (time.perf_counter() - started) * 1000.0
        # A cache hit generated no tokens, so it cost nothing, and lookup_cache
        # has already set this to zero. Recomputing from the replayed usage would
        # charge the tenant for work nobody did -- and because the avoided amount
        # is counted separately, the same money would appear twice in opposite
        # directions. The guard is conditional for that reason, and the test
        # holding it uses a model that is actually in the rate card: an
        # assertion that a cache hit costs zero proves nothing against a fixture
        # that costs zero however the code behaves.
        if not record.cache_hit:
            record.usd_cost = usd_cost(record.model, record.tokens_in, record.tokens_out)
        REQUEST_LATENCY.labels(backend=record.backend or "none", outcome=record.decision).observe(
            record.latency_ms / 1000.0
        )
        if record.ttft_ms is not None:
            TTFT.labels(backend=record.backend or "none").observe(record.ttft_ms / 1000.0)
        if record.usd_cost:
            USD_SPEND.labels(tenant=record.tenant_id, model=record.model).inc(record.usd_cost)
        if principal is not None:
            self.schedule_settlement(principal, admission, record)
        self.db.enqueue(record)

    # -- the request itself ---------------------------------------------------

    async def run_stream(
        self,
        candidates: list[BackendSpec],
        payload: dict,
        record: DecisionRecord,
        *,
        forward_usage: bool,
        started: float,
        headers: dict[str, str],
        principal: Principal,
        admission: Admission | None,
        lock: str | None = None,
        vector: list[float] | None = None,
    ) -> AsyncIterator[bytes]:
        """Proxy a streaming completion, forwarding every chunk as it lands.

        **Failover here is only possible before the first byte reaches the
        client.** Once a chunk has been forwarded the response is committed: the
        client has partial content and a status code, and silently restarting on
        another backend would splice two different generations into one answer.
        After that point a failure can only be reported as an SSE error event.

        That asymmetry with ``run_complete`` is real and is not worked around.
        It is the honest cost of streaming, and it is why time-to-first-token is
        also the window in which this gateway can still protect a caller.
        """
        try:
            outcome = StreamOutcome()
            spec = candidates[0]
            committed = False

            while True:
                outcome = StreamOutcome()
                record.backend = spec.name
                # Both, on every attempt. Failover can cross tiers, and a row
                # that named the backend but kept the requested model priced the
                # answer at the rate of a model that never ran.
                record.model = spec.model
                ROUTED.labels(backend=spec.name).inc()
                upstream_started = time.perf_counter()
                failure_kind: str | None = None
                failure: UpstreamFailure | None = None
                try:
                    async for chunk in stream_chat(
                        self.client_for(spec),
                        spec,
                        payload,
                        forward_usage=forward_usage,
                        outcome=outcome,
                        headers=headers,
                    ):
                        committed = True
                        yield chunk
                    record.decision = "allow"
                    record.status_code = 200
                except UpstreamFailure as exc:
                    failure_kind = exc.kind
                    failure = exc
                    UPSTREAM_ERRORS.labels(backend=spec.name, kind=exc.kind).inc()
                finally:
                    elapsed = time.perf_counter() - upstream_started
                    STAGE_LATENCY.labels(stage="upstream").observe(elapsed)
                    UPSTREAM_LATENCY.labels(backend=spec.name).observe(outcome.total_s)
                    self._record_attempt(spec, outcome, failure_kind, elapsed)

                if failure is None:
                    break

                # Uncommitted, another candidate left, and not a shed-worthy 429:
                # retry transparently. The client has seen nothing yet.
                remaining = candidates[candidates.index(spec) + 1 :] if spec in candidates else []
                if not committed and remaining and failure_kind != "http_429":
                    nxt = remaining[0]
                    FAILOVERS.labels(from_backend=spec.name, to_backend=nxt.name).inc()
                    record.attempts += 1
                    spec = nxt
                    continue

                if not committed:
                    FAILOVER_EXHAUSTED.inc()
                record.decision = "upstream_error"
                record.status_code = failure.status_code
                record.error = failure.message
                # The response may have already started; the only honest way to
                # signal a mid-stream failure over SSE is an error event, not a
                # status code.
                yield _sse_error(failure.message)
                break

        finally:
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
            # Nothing below may await. This block runs as the request scope is
            # torn down, and on a client disconnect that scope is already
            # cancelled -- so the first await here raises immediately and takes
            # everything after it with it. See schedule_store for what that cost
            # the cache, and schedule_release_slot for what it cost the log.
            self.schedule_store(principal, record, outcome, lock, vector)
            self.schedule_release_slot(principal, record)
            # Last, and awaited only because it is a coroutine: it suspends
            # nowhere, so no cancellation can be delivered into it.
            await self.finish(record, started, principal, admission)

    def _record_attempt(
        self, spec: BackendSpec, outcome: StreamOutcome, failure_kind: str | None, elapsed: float
    ) -> None:
        """Feed one attempt's result back into the breaker and latency window.

        Latency is only observed on success. A failure's duration is the time to
        fail, and letting that into the p95 window would make a backend that
        fails fast look like the fastest one available.
        """
        breaker = self.breakers[spec.name]
        if failure_kind is None:
            breaker.record_success()
            if outcome.finished:
                self.router.observe(spec.name, outcome.total_s)
            # A client that hung up proves only "at least this long": evidence
            # that the backend is slow, never that it is fast.
            elif elapsed > self.settings.shed_latency_low_s:
                self.router.observe(spec.name, elapsed)
        elif counts_as_failure(failure_kind):
            breaker.record_failure()

    async def run_complete(
        self,
        candidates: list[BackendSpec],
        payload: dict,
        record: DecisionRecord,
        *,
        headers: dict[str, str],
        principal: Principal,
        lock: str | None = None,
        vector: list[float] | None = None,
    ) -> dict:
        """Try each candidate in order until one answers.

        Non-streaming, so nothing has been sent to the client yet and failover is
        transparent. The streaming path cannot do this — see ``run_stream``.
        """
        last: UpstreamFailure | None = None
        for index, spec in enumerate(candidates):
            outcome = StreamOutcome()
            record.backend = spec.name
            record.model = spec.model
            record.attempts = index + 1
            ROUTED.labels(backend=spec.name).inc()
            upstream_started = time.perf_counter()
            failure_kind: str | None = None
            try:
                body = await complete_chat(
                    self.client_for(spec), spec, payload, outcome=outcome, headers=headers
                )
            except UpstreamFailure as exc:
                failure_kind = exc.kind
                last = exc
                UPSTREAM_ERRORS.labels(backend=spec.name, kind=exc.kind).inc()
            finally:
                elapsed = time.perf_counter() - upstream_started
                STAGE_LATENCY.labels(stage="upstream").observe(elapsed)
                UPSTREAM_LATENCY.labels(backend=spec.name).observe(outcome.total_s)
                self._record_attempt(spec, outcome, failure_kind, elapsed)

            if failure_kind is None:
                record.decision = "allow"
                record.status_code = 200
                self._apply_outcome(record, outcome)
                await self.store_in_cache(principal, record, outcome, lock, vector)
                return body

            # A 429 is the backend saying it is out of capacity. Moving that load
            # onto the next backend is how one overloaded backend takes down the
            # whole fleet, so shed instead of amplifying.
            if failure_kind == "http_429":
                break
            if index + 1 < len(candidates):
                FAILOVERS.labels(
                    from_backend=spec.name, to_backend=candidates[index + 1].name
                ).inc()

        FAILOVER_EXHAUSTED.inc()
        self._apply_outcome(record, StreamOutcome())
        # Nothing to store, but the lock is still held. Release it explicitly:
        # leaving it to the TTL would make every waiter behind this request sit
        # out its full budget waiting for an answer that failed.
        if self.cache is not None and lock is not None:
            await self.cache.release(principal.tenant_id, record.request_hash, lock)
        assert last is not None
        raise last

    @staticmethod
    def _apply_outcome(record: DecisionRecord, outcome: StreamOutcome) -> None:
        record.tokens_in = outcome.tokens_in
        record.tokens_out = outcome.tokens_out
        if outcome.ttft_s is not None:
            record.ttft_ms = outcome.ttft_s * 1000.0
        _warn_if_answerless(record, outcome)


def _sse_error(message: str) -> bytes:
    import json

    payload = {"error": {"message": message, "type": "api_error"}}
    return f"data: {json.dumps(payload, separators=(',', ':'))}\n\ndata: [DONE]\n\n".encode()


__all__ = ["GatewayService", "GatewayError"]


def _warn_if_answerless(record: DecisionRecord, outcome: StreamOutcome) -> None:
    """Notice a 200 that carries no answer, and charge for it honestly.

    A reasoning model emits its preamble in a separate field and only then the
    content the caller sees. If the output cap is smaller than that preamble the
    request completes normally -- 200, tokens billed, `finish_reason: "length"` --
    and `content` is the empty string. Nothing anywhere in the request path is an
    error, and the caller receives silence.

    This is not hypothetical and it is not exotic. Measured on this host,
    `qwen3.5:0.8b` -- **the cheap tier this project ships as a default** -- spends
    134 tokens deciding to say "Paris", and under the default 512-token cap it
    returns empty content for roughly half of a set of one-line questions. It was
    found by an eval that reported the model at 0.000 accuracy; the gateway
    serving it had nothing to say about it at all.

    Deliberately a counter and a log line rather than an error. The upstream did
    what it was asked and the tokens were really spent, so failing the request
    would be inventing a fault and refunding a real cost. What the operator needs
    is to know the cap is wrong for this model, which is a configuration question,
    not a request outcome.
    """
    if not outcome.tokens_out or outcome.text.strip():
        return
    ANSWERLESS_RESPONSES.labels(model=record.model or "unknown").inc()
    log.warning(
        "backend %s billed %d output tokens for model %r and returned no content "
        "(finish_reason=%r). The output cap is almost certainly below what this "
        "model spends before it starts answering -- a reasoning model's preamble "
        "counts against max_tokens. Raise LCP_MAX_OUTPUT_TOKENS_CAP or route this "
        "traffic elsewhere; the caller received an empty answer and was charged "
        "for it.",
        record.backend,
        outcome.tokens_out,
        record.model,
        outcome.finish_reason,
    )


def load_policy(settings: Settings) -> PolicyEngine | None:
    """Parse the policy file, or return None for the legacy allow-list path.

    Absent and malformed are deliberately different outcomes. Absent is a
    deployment that has not adopted declarative policy yet, and the
    per-principal allow-list still works; malformed is a deployment whose rules
    cannot be trusted, and starting anyway would mean serving traffic under
    whatever the last valid state happened to be.

    An unset setting is a third case and belongs with *absent*, but it does not
    arrive that way: ``Path("")`` is ``Path(".")``, which exists, so a blank
    ``LCP_POLICY_FILE`` sent the loader off to parse the working directory and
    the gateway died on ``IsADirectoryError``. Blank is normalised here. A path
    that is set but is not a file stays fatal -- someone meant to point this at
    rules, and quietly falling back to the allow-list would grant exactly the
    silent degradation ``from_file`` refuses.
    """
    configured = (settings.policy_file or "").strip()
    if not configured:
        log.info(
            "no policy file configured; using the per-principal allow-list in %s",
            settings.principals_file,
        )
        return None
    path = Path(configured)
    if path.exists() and not path.is_file():
        raise PolicyError(
            f"policy file {path} is a directory, not a file. Set LCP_POLICY_FILE "
            f"to a policy document or leave it empty to use the allow-list."
        )
    if not path.exists():
        log.info(
            "no policy file at %s; using the per-principal allow-list in %s",
            path,
            settings.principals_file,
        )
        return None
    engine = PolicyEngine.from_file(path)
    log.info("policy loaded from %s: %d rules", path, len(engine.document.rules))
    return engine


def _tightest(*values: int | None) -> int | None:
    present = [v for v in values if v is not None]
    return min(present) if present else None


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
