"""Configuration. Everything comes from the environment; nothing secret is in the repo.

Backends are declared as data rather than wired in code so that adding the
second and third backend is a configuration change, and so that a later
declarative policy engine has something to bind rules to.
"""

from __future__ import annotations

from functools import lru_cache

from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class BackendSpec(BaseModel):
    """One upstream inference endpoint plus the properties the router selects on."""

    name: str
    base_url: str
    model: str
    # Coarse preference signal for the router: 'cheap' | 'mid' | 'expensive'.
    tier: str = "mid"
    # Relative capability weight, used when a policy asks for the best available.
    quality: int = 1
    timeout_s: float = 120.0
    # Applied to the connect phase only. A backend that has not accepted the
    # connection quickly is a different failure from one that is slow to
    # generate, and only the first is worth giving up on early.
    connect_timeout_s: float = 5.0


# The development signing secret. It is in this repository and in `.env.example`,
# so it authenticates nobody: see `auth.check_jwt_secret`.
PUBLISHED_JWT_SECRET = "dev-only-published-in-the-repo-not-a-real-secret"
# The earlier value stays refused: copies of the old `.env.example` still hold it.
PUBLISHED_JWT_SECRETS = frozenset({PUBLISHED_JWT_SECRET, "dev-only-not-a-real-secret"})


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="LCP_", env_file=".env", extra="ignore", protected_namespaces=()
    )

    # --- service -------------------------------------------------------------
    host: str = "127.0.0.1"
    port: int = 8080
    log_level: str = "info"

    # --- infrastructure ------------------------------------------------------
    database_url: str = "postgresql+asyncpg://lcp:lcp@localhost:5433/lcp"

    # --- auth ----------------------------------------------------------------
    # HS256 shared secret. Never committed; overridden from the environment.
    # A symmetric secret is fine for a single-issuer, single-verifier gateway;
    # the moment a third party needs to mint tokens this should become RS256
    # with a published JWKS, and the algorithm is configurable for that reason.
    jwt_secret: str = PUBLISHED_JWT_SECRET
    # Lets the gateway start on the published secret above, for local runs and
    # load tests. Off by default so that forgetting LCP_JWT_SECRET stops startup
    # instead of accepting tokens anyone can sign.
    allow_dev_jwt_secret: bool = False
    jwt_algorithm: str = "HS256"
    jwt_audience: str = "llm-control-plane"
    jwt_issuer: str = "llm-control-plane-dev"
    # Entitlements live server-side, not in the token. See principals.py.
    principals_file: str = "config/principals.json"
    # Declarative rules, versioned in git. Absent means the legacy path: the
    # per-principal allow-list in principals.json. Present but malformed is
    # **fatal** -- a gateway that started having silently ignored its rules is
    # worse than one that refused to start.
    policy_file: str = "config/policy.yaml"
    # Exists so the step-2 baseline measurement could run without auth in the
    # path. Startup logs a warning when it is off, because an auth-optional
    # gateway that nobody noticed is an incident report waiting to happen.
    auth_required: bool = True

    # --- admission control ---------------------------------------------------
    redis_url: str = "redis://localhost:6380/0"
    # Hard ceiling on generated tokens, applied to every request regardless of
    # what it asked for and regardless of whether it asked at all. An unbounded
    # max_tokens is how one request eats a month of budget.
    max_output_tokens_cap: int = 512
    # cl100k_base is OpenAI's tokeniser and these are llama/phi/mistral models,
    # so it will not agree with them. That is expected; the disagreement is
    # measured rather than assumed. See estimation.py.
    estimator_encoding: str = "cl100k_base"

    # --- cache ---------------------------------------------------------------
    # Off by default. A cache changes what a caller receives — the same request
    # returns an older answer — and that is a decision an operator should make
    # deliberately rather than inherit. It also means the baseline measurement
    # is of the gateway, not of the gateway's hit rate.
    cache_enabled: bool = False
    cache_ttl_seconds: int = 3600
    # 'tenant' | 'global'. Per-tenant by default: whether tenant A's answer may
    # be served to tenant B is a data-governance question, and a gateway must
    # not answer it silently on their behalf. 'global' raises the hit rate and
    # lowers modelled cost, which is exactly why it must be opt-in.
    cache_scope: str = "tenant"
    # Single-flight: one caller goes upstream per key, the rest wait briefly for
    # its answer. On with the cache. The switch exists so the load test can run
    # both arms — a fix for a measured defect that cannot be measured against
    # the defect is an assertion, not a result.
    cache_single_flight: bool = True
    # Bounds how long a crashed leader can block others. Must expire well before
    # the upstream timeout (120s), not after it.
    cache_lock_ttl_seconds: float = 30.0
    # How long a follower waits before calling upstream itself. Deliberately
    # short against measured mean upstream latency (~1223 ms, see the README's
    # stage table): a waiter that blocks longer than the call it is avoiding has
    # made the request slower.
    cache_wait_seconds: float = 2.0

    # --- semantic cache ------------------------------------------------------
    # Off by default, and for a stronger reason than the exact-match cache is.
    # An exact hit returns the answer to *this* request. A semantic hit returns
    # the answer to a request a number judged close enough, so this is the only
    # layer in the gateway that can be **wrong**. Turning it on is accepting a
    # measured false-hit rate, not enabling a free optimisation.
    semantic_cache_enabled: bool = False
    # Measured, not chosen: see evals/README.md. On 80 labelled pairs, 0.95
    # serves 37.5% of paraphrases against a 5% false-hit rate on an adversarial
    # near-miss set. It is the knee, not a safe point -- the lowest threshold
    # with zero false hits is 0.995, and it serves nothing at all. Raise it if a
    # wrong answer is expensive in your workload; the table in evals/ is what
    # that decision needs.
    semantic_threshold: float = 0.95
    # Ceiling on vectors held per partition. The search is a dot product against
    # every entry, so this bounds both lookup cost and the memory each gateway
    # process holds.
    semantic_max_entries: int = 512
    # Coalesce a request onto a *near* one that is already generating, rather
    # than only onto an identical one.
    #
    # This is the window the semantic cache structurally cannot cover: while the
    # leader is still generating there is no stored answer, so the index has
    # nothing to find and every paraphrase arriving in that window goes upstream.
    # Measured: two concurrent paraphrases produce two generations. On a
    # serialising GPU each duplicate is ~1 s, which is two orders of magnitude
    # more than the embedding round trip.
    #
    # Off by default, and requires the semantic cache, because it accepts the
    # *same* false-hit rate on a different corpus. A wrong answer here is a
    # neighbour's answer served to a request that never had one of its own --
    # identical in kind to a semantic hit, and marked identically. Turning it on
    # is a decision about that rate, not a free optimisation.
    semantic_coalesce_enabled: bool = False

    # --- embeddings ----------------------------------------------------------
    # Prompt embeddings, for the semantic cache. Blank base_url means "the same
    # Ollama the backends use"; it is split out for the case where embeddings
    # should not compete with generation for the same GPU, which on this host
    # they do — the model costs 567 MiB of a ~6 GB budget.
    embedding_base_url: str = ""
    embedding_model: str = "nomic-embed-text"
    embedding_timeout_s: float = 5.0
    # nomic-embed-text is prefix-trained. Both sides of a cache comparison are
    # queries, so the same prefix goes on both; see embeddings.py.
    embedding_prefix: str = "search_query: "

    # --- concurrency ---------------------------------------------------------
    # Per-tenant in-flight ceiling applied to every tenant without its own
    # max_in_flight. 0 means unlimited, which is the behaviour the
    # noisy-neighbour campaign measured: a neighbour's burst cost the victim
    # 6.6x its p95. A spend ceiling bounds cost; only this bounds queue
    # occupancy, and queue occupancy is what a neighbour feels.
    default_max_in_flight: int = 0
    # How long an in-flight counter survives without being touched. Longer than
    # the slowest legitimate request (upstream timeout is 120s) so a busy tenant
    # never has its counter expire underneath it, short enough that a slot
    # leaked by a crash drains in minutes rather than never.
    inflight_ttl_seconds: int = 300

    # --- request rate --------------------------------------------------------
    # Sustained requests per second per tenant, for every tenant without its own
    # entitlement. 0 means unlimited, matching default_max_in_flight, and it is
    # the default for the same reason: a limit nobody asked for that silently
    # refuses production traffic is worse than the burst it would have prevented.
    #
    # This is the only one of the three limits that bounds the *gateway's* own
    # work. A concurrency cap bounds the backend queue and a quota bounds spend;
    # both still let a tenant spend the gateway's CPU being refused, which the
    # noisy-neighbour A4 arm measured at 103,464 attempts in 120 seconds.
    default_requests_per_second: float = 0.0
    # Bucket capacity: how much of a burst is tolerated above the sustained
    # rate. 0 derives one second's worth. A bucket sized exactly at the rate is
    # a metronome rather than a rate limit -- see ratelimit.effective_burst.
    default_rate_burst: int = 0
    # A bucket only has to outlive its own refill time; past that an absent key
    # and a full bucket mean the same thing.
    ratelimit_ttl_seconds: int = 300

    # --- load shedding -------------------------------------------------------
    # Off by default, for the reason the semantic cache is: this is the second
    # of only two layers here that can serve an answer other than the one that
    # was asked for. Turning it on is accepting a measured quality loss, and it
    # will not turn on without the measurement -- see shed.py and
    # evals/shed_quality.py.
    #
    # **Which pair may be shed is not configured here.** It comes from the
    # quality report: the gateway sheds the pair that was measured, and nothing
    # else. Pointing this at a different model means measuring that model.
    shed_enabled: bool = False
    shed_quality_report: str = "evals/results/shed_quality.json"
    # Accuracy the operator is willing to give up, compared against the *upper
    # bound* of the report's 95% interval rather than its point estimate. 0.10
    # was chosen before the first measurement was run, not after seeing one.
    shed_max_quality_delta: float = 0.10
    # Watermarks on the backend's observed rolling p95, in seconds. They must
    # straddle: shedding lowers the p95 that triggered it, so a single threshold
    # oscillates at the request rate. The default high mark is deliberately well
    # above this host's measured p95 for a healthy backend (~0.5 s) -- shedding
    # is for pressure, not for slowness.
    shed_latency_high_s: float = 8.0
    shed_latency_low_s: float = 4.0
    # Fraction of a tenant's monthly quota at which its traffic starts being
    # answered by the cheaper model, so it keeps getting answers instead of
    # hitting a hard 429 at the ceiling. A tenant with no quota never triggers
    # this: it has no ceiling to approach.
    shed_spend_high: float = 0.90
    shed_spend_low: float = 0.75
    # How long a shed backend may produce no observations before a few requests
    # are sent to it to see whether it recovered. Without this the latch is
    # permanent: no traffic means no new p95, and the frozen one never falls
    # below the low watermark.
    shed_recovery_seconds: float = 30.0
    # Whether a request that *named* its model must consent before being served
    # a different one. On by default, because the router already treats a named
    # model as a correctness statement rather than a preference, and quietly
    # overriding it here would contradict that. Consent is the
    # `x-lcp-allow-downgrade` request header. A request that named no model has
    # already delegated the choice and needs no header.
    shed_require_consent: bool = True

    # --- ops dashboard -------------------------------------------------------
    # Off by default, and not because it is unfinished. The page shows **every
    # tenant's spend and request volume** in one table, which is exactly the
    # cross-tenant view the rest of this gateway works to prevent. Turning it on
    # is a deliberate act, and it belongs on an interface operators reach and
    # callers do not.
    ops_dashboard_enabled: bool = False
    # How far back the aggregates look. Bounded because "all time" over a table
    # that grows forever is a query with unbounded cost and an answer dominated
    # by history nobody is looking at.
    ops_window_minutes: int = 15

    # --- admin surface -------------------------------------------------------
    # Separate from ops_dashboard_enabled, and deliberately not folded into it:
    # reading every tenant's spend and rewriting every tenant's entitlements are
    # not the same risk, and an operator who wants the first should not have to
    # accept the second. Off by default, and the routes are not registered when
    # it is off -- see _register_admin for why a 404 is not good enough.
    admin_enabled: bool = False
    # Shared secret for the write endpoints, compared with compare_digest.
    # **Unset means every write is refused with 503**, not that writes are open:
    # a surface that rewrites who may call what must not be reachable by anything
    # that can reach the page. Reads carry no credential, like /ops.
    admin_token: str = ""

    # --- limits --------------------------------------------------------------
    max_request_bytes: int = 256 * 1024

    # --- backends ------------------------------------------------------------
    ollama_base_url: str = "http://localhost:11434"
    # TWO backends by default, not three. Measured on this host with each model
    # loaded alone (/api/ps, OLLAMA_NUM_PARALLEL=1):
    #
    #   qwen3.5:0.8b   2070 MiB
    #   llama3.2:1b    2052 MiB
    #   phi3:mini      3814 MiB   (5606 at NUM_PARALLEL=2)
    #
    # The card is 8188 MiB. All three need ~7.9 GB with nothing else running,
    # and the on-disk sizes that suggested 4.54 GB understate the loaded
    # footprint by two to three times. Routing across a set that does not fit
    # does not fail -- Ollama evicts and reloads at ~54s each -- so the load
    # test would measure paging and report it as gateway latency.
    #
    # cheap+mid is the default because the committed load test names
    # llama3.2:1b, so the published numbers stay reproducible. For a wider tier
    # gap set LCP_ENABLED_BACKENDS=cheap,expensive (2070 + 3814 = 5884 MiB,
    # also fits) and change LOADTEST_MODEL to match -- the two must agree or the
    # gateway answers 404 for the model the load test asks for.
    enabled_backends: str = Field(default="cheap,mid")
    # Ordering applied when the caller does not name a model: cheapest | fastest
    # | quality. 'fastest' reads each backend's observed rolling p95, not a
    # static guess, so it needs traffic before it means anything.
    routing_policy: str = "cheapest"

    # All three tiers are *declared* here; which of them are active is
    # enabled_backends above, and it is two, not three. The measured VRAM for
    # all three is ~7.9 GB against an 8188 MiB card, so a three-backend resident
    # set thrashes. Size them by measured VRAM (`/api/ps`), never by the on-disk
    # figures: those understate the loaded footprint by two to three times, and
    # the arithmetic they suggest — 4.54 GB, comfortably resident — is wrong.
    @property
    def backends(self) -> list[BackendSpec]:
        base = self.ollama_base_url
        return [
            BackendSpec(name="cheap", base_url=base, model="qwen3.5:0.8b", tier="cheap", quality=1),
            BackendSpec(name="mid", base_url=base, model="llama3.2:1b", tier="mid", quality=2),
            BackendSpec(
                name="expensive", base_url=base, model="phi3:mini", tier="expensive", quality=3
            ),
        ]

    @property
    def embedding_endpoint(self) -> str:
        """Where embeddings come from. Defaults to the generation endpoint.

        Shared by default because that is the honest configuration on this host —
        one card, one Ollama — and because a semantic cache whose embeddings run
        somewhere else has a different cost profile than the one measured here.
        """
        return self.embedding_base_url or self.ollama_base_url

    def active_backends(self) -> list[BackendSpec]:
        wanted = [n.strip() for n in self.enabled_backends.split(",") if n.strip()]
        by_name = {b.name: b for b in self.backends}
        missing = [n for n in wanted if n not in by_name]
        if missing:
            raise ValueError(f"unknown backend(s) in LCP_ENABLED_BACKENDS: {missing}")
        return [by_name[n] for n in wanted]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
