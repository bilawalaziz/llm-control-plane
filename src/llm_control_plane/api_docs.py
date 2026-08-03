"""What the published API says about itself.

The schema is written here by hand, which needs a reason, and it is this: the
chat route reads its body as a raw ``Request`` rather than a pydantic model, so
FastAPI has nothing to generate a schema *from*. That is deliberate — the body is
an OpenAI-compatible passthrough, and a model would either constrain a payload
this gateway does not own or degrade to "any object", which documents nothing.

So the parts a caller actually needs are described explicitly: an example body,
the response headers that say what happened to the request, and the refusal
envelope with the status code each refusal uses. Left to the default, the
published operation was a POST with no body, no examples and no headers — which
is worse than no spec, because it looks like one.

**What is not here is not an omission.** ``/ops`` and ``/admin`` are registered
with ``include_in_schema=False``: a route that exists tells an unauthenticated
prober what this deployment could be made to expose, and the enabled-by-default
answer to that is nothing. See ``_register_ops``.

``api/openapi.json`` is this, exported. ``scripts/export_openapi.py`` writes it
and a test fails when the file and the app disagree.
"""

from __future__ import annotations

# Every refusal uses the OpenAI error envelope, so a client's existing error
# handling keeps working. The type strings come from errors.py.
ERROR_SCHEMA = {
    "type": "object",
    "properties": {
        "error": {
            "type": "object",
            "properties": {
                "message": {"type": "string"},
                "type": {
                    "type": "string",
                    "enum": [
                        "invalid_request_error",
                        "permission_error",
                        "rate_limit_error",
                        "api_error",
                        "gateway_error",
                    ],
                },
            },
            "required": ["message", "type"],
        }
    },
}

_ERROR_CONTENT = {"application/json": {"schema": ERROR_SCHEMA}}

# Named once: the same block documents the answer and every refusal that carries
# spend headers, and three copies would be three things to update.
_QUOTA_HEADERS = {
    "x-quota-limit-usd": {
        "description": "The tenant's monthly ceiling, modelled USD.",
        "schema": {"type": "string"},
    },
    "x-quota-used-usd": {
        "description": "Spent this window, including this request's reservation.",
        "schema": {"type": "string"},
    },
    "x-quota-remaining-usd": {
        "description": "What is left of the ceiling.",
        "schema": {"type": "string"},
    },
    "x-quota-window": {
        "description": "The window these figures belong to, e.g. 2026-08.",
        "schema": {"type": "string"},
    },
}

CHAT_SUMMARY = "Chat completion, through the control plane"

CHAT_DESCRIPTION = """
OpenAI-compatible: same path, same request body, same SSE framing, same error
envelope. Point an existing SDK at this base URL and change nothing else.

What happens between the request and the model is the point of the service.
In order: authentication, the tenant's request-rate limit, validation, policy,
the cache, spend admission, the tenant's in-flight cap, then routing to a
backend. Any of those can refuse, and each refusal has its own status code and
its own row in the decision log.

**Read `x-lcp-cache` before trusting a fast answer.** `miss` was generated for
this request. `hit` is a replay of an identical earlier request. `semantic` is
the answer to a *different* request that a similarity score judged close
enough — at the measured threshold roughly one in twenty of those judgements is
wrong on an adversarial set, which is why the header exists rather than the
distinction being left to be inferred from latency.

Streaming is a passthrough: bytes are not buffered, and failover to another
backend is only possible before the first one reaches you.
""".strip()

CHAT_COMPLETIONS = {
    "requestBody": {
        "required": True,
        "content": {
            "application/json": {
                "schema": {
                    "type": "object",
                    "required": ["messages"],
                    "properties": {
                        "model": {
                            "type": "string",
                            "description": (
                                "Optional. Naming a model is a correctness statement, not a "
                                "preference: the gateway will refuse rather than substitute. "
                                "Omit it to let routing choose by the configured policy."
                            ),
                        },
                        "messages": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "required": ["role", "content"],
                                "properties": {
                                    "role": {
                                        "type": "string",
                                        "enum": ["system", "user", "assistant"],
                                    },
                                    "content": {"type": "string"},
                                },
                            },
                        },
                        "max_tokens": {
                            "type": "integer",
                            "description": (
                                "Capped by the principal's entitlement and by the service-wide "
                                "ceiling, whichever is smaller. An absent value is not unbounded."
                            ),
                        },
                        "stream": {"type": "boolean"},
                        "temperature": {"type": "number"},
                    },
                },
                "examples": {
                    "ask": {
                        "summary": "A question, routed by the gateway's own policy",
                        "value": {
                            "messages": [{"role": "user", "content": "What is a control plane?"}],
                            "max_tokens": 128,
                        },
                    },
                    "named-model": {
                        "summary": "A named model, which will be refused if not entitled",
                        "value": {
                            "model": "llama3.2:1b",
                            "messages": [{"role": "user", "content": "Summarise this policy."}],
                            "max_tokens": 256,
                        },
                    },
                    "streamed": {
                        "summary": "Streamed, unbuffered, with usage on the final chunk",
                        "value": {
                            "model": "llama3.2:1b",
                            "messages": [
                                {"role": "user", "content": "Write a haiku about queues."}
                            ],
                            "stream": True,
                            "stream_options": {"include_usage": True},
                        },
                    },
                },
            }
        },
    },
    "responses": {
        "200": {
            "description": (
                "A completion. `text/event-stream` when `stream` was true, otherwise JSON. "
                "A 200 can carry empty content: a cap smaller than a reasoning model's "
                "preamble spends the tokens and returns nothing, which is counted as "
                "`lcp_answerless_responses_total` rather than turned into an error."
            ),
            "headers": {
                "x-lcp-cache": {
                    "description": "miss | hit | semantic — where this answer came from.",
                    "schema": {"type": "string", "enum": ["miss", "hit", "semantic"]},
                },
                "x-trace-id": {
                    "description": "Correlates with the decision-log row for this request.",
                    "schema": {"type": "string"},
                },
                **_QUOTA_HEADERS,
            },
        },
        "400": {"description": "Malformed body.", "content": _ERROR_CONTENT},
        "401": {
            "description": "No credential, or one this gateway will not verify.",
            "content": _ERROR_CONTENT,
        },
        "403": {
            "description": (
                "Policy refused it. Deliberately not 429: the call is not permitted, "
                "not deferred, and retrying will not help."
            ),
            "content": _ERROR_CONTENT,
        },
        "404": {
            "description": "A model was named that no enabled backend serves.",
            "content": _ERROR_CONTENT,
        },
        "413": {"description": "Body over the size cap.", "content": _ERROR_CONTENT},
        "429": {
            "description": (
                "One of three different limits: monthly spend, the tenant's request rate, "
                "or the tenant's in-flight cap. They bound different resources and the "
                "message says which one refused."
            ),
            "headers": {
                "retry-after": {
                    "description": "Seconds. Present on every 429.",
                    "schema": {"type": "string"},
                },
                **_QUOTA_HEADERS,
            },
            "content": _ERROR_CONTENT,
        },
        "502": {
            "description": "The backend failed and failover could not help.",
            "content": _ERROR_CONTENT,
        },
        "503": {"description": "No backend was available to take it.", "content": _ERROR_CONTENT},
    },
}

HEALTHZ_SUMMARY = "Liveness"
HEALTHZ_DESCRIPTION = (
    "Answers while the process is up. It does **not** check Postgres, Redis or any "
    "backend: a liveness probe that fails when a dependency is unhappy restarts the "
    "one component that was still working."
)

METRICS_SUMMARY = "Prometheus metrics"
METRICS_DESCRIPTION = (
    "The full `lcp_*` series in text exposition format — latency by stage and backend, "
    "cache and semantic-cache outcomes, per-tenant spend and in-flight, breaker state, "
    "and each refusal reason counted separately. `observability/` holds a Prometheus "
    "scrape config and a Grafana dashboard built on exactly these names."
)

API_DESCRIPTION = """
An OpenAI-compatible gateway in front of local models, which decides **who may
call what**, **what it may cost**, and **how much of a saturated backend one
tenant may hold**.

Three paths are published here. The operator surfaces — `/ops` for what traffic
did and `/admin` for changing the rules — are deliberately absent from this
document and are not registered at all unless enabled, because a route that
exists tells a prober what a deployment could be made to expose.

**Every USD figure this API reports is modelled, never billed.** The backends are
local models and real spend is zero; the numbers come from a published rate card
for the equivalent hosted models, recorded in one file with its source and
retrieval date.
""".strip()
