"""Prometheus collectors.

Stage histograms are deliberately separate from the end-to-end histogram. "The
gateway adds 40 ms at p99" is not an actionable statement; "the gateway adds
40 ms at p99, of which 31 ms is the quota round trip" is.
"""

from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram

# Buckets span three orders of magnitude because the interesting numbers here
# are milliseconds (gateway stages) and tens of seconds (a queued backend).
LATENCY_BUCKETS = (
    0.001,
    0.0025,
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
    20.0,
    30.0,
    60.0,
    120.0,
)
STAGE_BUCKETS = (
    0.0001,
    0.00025,
    0.0005,
    0.001,
    0.0025,
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
)

REQUEST_LATENCY = Histogram(
    "lcp_request_duration_seconds",
    "End-to-end gateway latency.",
    labelnames=("backend", "outcome"),
    buckets=LATENCY_BUCKETS,
)

TTFT = Histogram(
    "lcp_time_to_first_token_seconds",
    "Time from request arrival to the first content token leaving the gateway.",
    labelnames=("backend",),
    buckets=LATENCY_BUCKETS,
)

UPSTREAM_LATENCY = Histogram(
    "lcp_upstream_duration_seconds",
    "Time spent in the upstream call, per backend.",
    labelnames=("backend",),
    buckets=LATENCY_BUCKETS,
)

STAGE_LATENCY = Histogram(
    "lcp_stage_duration_seconds",
    "Time spent in one gateway stage: auth, policy, cache, admission, upstream.",
    labelnames=("stage",),
    buckets=STAGE_BUCKETS,
)

CACHE_EVENTS = Counter(
    "lcp_cache_events_total", "Exact-match cache outcomes.", labelnames=("event",)
)
CACHE_COST_AVOIDED = Counter(
    "lcp_cache_usd_cost_avoided_total",
    "Modelled USD not spent because a request was served from cache. Modelled, not billed.",
)
SEMANTIC_EVENTS = Counter(
    "lcp_semantic_cache_events_total",
    "Semantic cache outcomes. Separate from lcp_cache_events_total because the "
    "two layers answer different questions and fail in different ways: an exact "
    "miss is cheap, a semantic miss has already paid for an embedding.",
    labelnames=("event",),
)
SEMANTIC_SIMILARITY = Histogram(
    "lcp_semantic_similarity",
    "Cosine similarity of the nearest entry in the index, whether or not it was "
    "close enough to serve. The 'miss' population is the one that says whether "
    "the threshold is set anywhere near the workload.",
    labelnames=("outcome",),
    # Cosine on a prefix-trained embedding model does not use the bottom of its
    # range: unrelated prompts sit around 0.6, and every decision worth seeing
    # happens above 0.85. Uniform buckets would put the entire distribution in
    # one of them.
    buckets=(
        0.0,
        0.5,
        0.6,
        0.7,
        0.75,
        0.8,
        0.85,
        0.875,
        0.9,
        0.92,
        0.94,
        0.95,
        0.96,
        0.97,
        0.98,
        0.99,
        1.0,
    ),
)
SEMANTIC_INDEX_SIZE = Gauge(
    "lcp_semantic_index_entries",
    "Vectors in the in-process copy of one scope's index.",
    labelnames=("scope",),
)
EMBEDDING_LATENCY = Histogram(
    "lcp_embedding_duration_seconds",
    "One embedding round trip. Measured apart from the semantic stage it sits "
    "inside: the stage is embed + search, and only splitting them says which of "
    "the two a semantic cache actually costs you.",
    buckets=STAGE_BUCKETS,
)
EMBEDDING_COALESCED = Counter(
    "lcp_embedding_coalesced_total",
    "Embedding calls that joined one already in flight for the same prepared "
    "text instead of making their own round trip. Against "
    "lcp_embedding_duration_seconds_count this is the share of the semantic "
    "stage's cost that duplicate concurrent prompts were paying twice.",
)
EMBEDDING_FAILURES = Counter(
    "lcp_embedding_failures_total",
    "Embedding calls that produced no usable vector. Each one is a semantic "
    "lookup that silently did not happen, so a non-zero value explains a hit "
    "rate of zero that would otherwise look like a threshold problem.",
    labelnames=("reason",),
)
BREAKER_TRIPS = Counter(
    "lcp_breaker_trips_total", "Circuit breaker transitions to open.", labelnames=("backend",)
)
BREAKER_STATE = Gauge(
    "lcp_breaker_state",
    "Circuit breaker state: 0 closed, 1 half-open, 2 open.",
    labelnames=("backend",),
)
CONCURRENCY_REJECTIONS = Counter(
    "lcp_concurrency_rejections_total",
    "Requests refused because the tenant was already at its in-flight ceiling. "
    "Distinct from a quota rejection: the tenant has budget, it is holding too "
    "much of a shared backend at once.",
    labelnames=("tenant",),
)
CONCURRENCY_IN_FLIGHT = Gauge(
    "lcp_concurrency_in_flight",
    "Requests currently occupying a backend slot, per tenant.",
    labelnames=("tenant",),
)
RATE_LIMIT_REJECTIONS = Counter(
    "lcp_rate_limit_rejections_total",
    "Requests refused because the tenant exceeded its allowed request rate. The "
    "third of three rejection counters and distinct from both: a quota rejection "
    "means the tenant is out of budget, a concurrency rejection means it holds "
    "too much of the backend at once, and this one means it is asking too often "
    "regardless of how little each request would have cost or occupied.",
    labelnames=("tenant",),
)
QUOTA_REJECTIONS = Counter(
    "lcp_quota_rejections_total",
    "Requests refused by pre-flight admission control.",
    labelnames=("reason",),
)
SHED_EVENTS = Counter(
    "lcp_shed_events_total",
    "Requests answered by a cheaper model than the router would otherwise have "
    "chosen. Not a rejection: the caller got an answer, from somewhere else.",
    labelnames=("reason", "from_model", "to_model"),
)
SHEDDING_BACKENDS = Gauge(
    "lcp_shedding_backends",
    "1 while a backend's traffic is being diverted to a cheaper one. A latch, "
    "not a threshold crossing: it stays set between the two watermarks.",
    labelnames=("backend",),
)
AUTH_FAILURES = Counter("lcp_auth_failures_total", "Rejected credentials.", labelnames=("reason",))
POLICY_DENIALS = Counter(
    "lcp_policy_denials_total", "Requests denied by policy evaluation.", labelnames=("rule",)
)
UPSTREAM_ERRORS = Counter(
    "lcp_upstream_errors_total", "Upstream call failures.", labelnames=("backend", "kind")
)
ROUTED = Counter("lcp_routed_total", "Requests dispatched to a backend.", labelnames=("backend",))
FAILOVERS = Counter(
    "lcp_failovers_total",
    "Requests that moved to the next candidate after a backend failed.",
    labelnames=("from_backend", "to_backend"),
)
FAILOVER_EXHAUSTED = Counter(
    "lcp_failover_exhausted_total",
    "Requests where every candidate backend failed.",
)
MODEL_NOT_AVAILABLE = Counter(
    "lcp_model_not_available_total",
    "Requests naming a model no configured backend serves. A non-zero value "
    "usually means the enabled backend set and what callers expect have drifted.",
    labelnames=("model",),
)
ALL_BACKENDS_OPEN = Counter(
    "lcp_all_backends_open_total",
    "Requests refused because every permitted backend had an open breaker. "
    "Distinct from a policy denial: the caller was entitled, the fleet was not available.",
)
DECISION_LOG_WRITE_FAILURES = Counter(
    "lcp_decision_log_write_failures_total", "Decision-log rows that could not be persisted."
)
TOKEN_ESTIMATE_ERROR = Histogram(
    "lcp_token_estimate_error_ratio",
    "(estimated prompt tokens - actual) / actual. Negative means the estimate was low.",
    buckets=(-1.0, -0.5, -0.25, -0.1, -0.05, -0.01, 0.0, 0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.0),
)
ANSWERLESS_RESPONSES = Counter(
    "lcp_answerless_responses_total",
    "Successful responses that billed output tokens and carried no content. The "
    "signature of an output cap smaller than a reasoning model's preamble: the "
    "caller gets a 200, an empty answer, and a real charge.",
    labelnames=("model",),
)
UNPRICED_REQUESTS = Counter(
    "lcp_unpriced_model_requests_total",
    "Requests for a model with no rate-card entry. Their modelled cost is zero, "
    "so they consume no quota -- which is a configuration problem, not a discount.",
    labelnames=("model",),
)
USD_SPEND = Counter(
    "lcp_modelled_usd_total",
    "Cumulative modelled spend. Modelled from a published rate card, never billed.",
    labelnames=("tenant", "model"),
)
