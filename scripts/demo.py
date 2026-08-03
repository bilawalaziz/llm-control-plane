"""Drive one of everything through a running gateway, so the panels have a story.

    make run        # or make run-stub, in another terminal
    make demo

**This is a demonstration, not a measurement.** It writes nothing to
`loadtest/results/`, it does not control for warm-up, arrival timing or
contention, and no number it prints should ever be quoted. The campaigns under
`loadtest/` are the measurements, and `rules/measurement.md` governs them. The
distinction matters here more than it looks: a script that produced numbers
*shaped* like results is exactly how a demo run ends up in a table.

What it does is provoke each decision the gateway can make — a cache hit, a
policy refusal, a concurrency refusal — because an empty dashboard demonstrates
nothing and a dashboard showing only successes demonstrates half of it.

It adapts to how the gateway was started rather than requiring flags: the cache
and the semantic cache are off by default, and each step says what it observed
and, when a layer is off, what to set to see it.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import uuid
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from llm_control_plane.auth import issue_token  # noqa: E402
from llm_control_plane.config import get_settings  # noqa: E402
from llm_control_plane.service import load_principals  # noqa: E402

GATEWAY = os.environ.get("LCP_DEMO_GATEWAY_URL", "http://127.0.0.1:8080")

# Long enough to be a real generation, short enough that the whole demo finishes
# while somebody is still watching it.
MAX_TOKENS = 64

# Every run asks something nobody has asked before, so the first request is
# always a miss. Without this the second run of the demo is a wall of cache hits
# and the step that exists to show a miss becoming a hit shows neither.
RUN = uuid.uuid4().hex[:8]

QUESTION = f"In one sentence, what does an API gateway do? (run {RUN})"
# A different question with the same meaning. The exact cache cannot match this
# and the semantic cache is the layer that can.
PARAPHRASE = f"In one sentence, explain the job of an API gateway. (run {RUN})"


class Step:
    """One numbered thing, with what it is supposed to show written next to it."""

    def __init__(self, number: int, title: str, why: str) -> None:
        self.number = number
        self.title = title
        self.why = why

    def __enter__(self) -> Step:
        print(f"\n\033[1m{self.number}. {self.title}\033[0m")
        print(f"   {self.why}")
        return self

    def __exit__(self, *exc) -> None:
        return None

    def observed(self, line: str) -> None:
        print(f"   → {line}")


def token_for(subject: str) -> str:
    settings = get_settings()
    store = load_principals(settings)
    principal = store.get(subject)
    if principal is None:
        known = ", ".join(sorted(store.principals)) or "(none)"
        raise SystemExit(f"unknown subject {subject!r}. Known: {known}")
    return issue_token(settings, principal.subject, tenant_id=principal.tenant_id)


def body(question: str, *, model: str | None = None, max_tokens: int = MAX_TOKENS) -> dict:
    payload: dict = {
        "messages": [{"role": "user", "content": question}],
        "max_tokens": max_tokens,
    }
    if model:
        payload["model"] = model
    return payload


def describe(response: httpx.Response) -> str:
    """One line: what the gateway decided, and what it says about the answer."""
    if response.status_code >= 400:
        message = response.json().get("error", {}).get("message", "")
        return f"HTTP {response.status_code} — {message}"
    cache = response.headers.get("x-lcp-cache", "?")
    content = response.json()["choices"][0]["message"]["content"]
    words = len(content.split())
    empty = " \033[33m(a 200 carrying no answer)\033[0m" if not content.strip() else ""
    # No quota header on a cache hit, because a hit reserves nothing: it did not
    # perform inference, so there was no spend to admit. Printing "$?" there made
    # a working cache look like a missing header.
    spent = response.headers.get("x-quota-used-usd")
    cost = f"tenant spend so far ${spent}" if spent else "nothing spent — no model ran"
    return f"HTTP 200  cache={cache}  {words} words{empty}  {cost}"


async def ordinary_traffic(client: httpx.AsyncClient, tokens: dict[str, str]) -> None:
    with Step(1, "Ordinary traffic", "Two teams, two models, nothing unusual.") as step:
        for subject, model in (
            ("acme-prod", None),
            ("acme-prod", "llama3.2:1b"),
            ("acme-batch", "qwen3.5:0.8b"),
        ):
            named = model or "no model named — routing chooses"
            response = await client.post(
                "/v1/chat/completions",
                json=body(QUESTION + f" ({subject}/{named})"),
                headers={"authorization": f"Bearer {tokens[subject]}"},
            )
            step.observed(f"{subject:11} {named:32} {describe(response)}")


async def exact_cache(client: httpx.AsyncClient, tokens: dict[str, str]) -> None:
    with Step(
        2,
        "The same question, twice",
        "The second one should be answered from the cache: no model runs, nothing is spent.",
    ) as step:
        headers = {"authorization": f"Bearer {tokens['acme-prod']}"}
        first = await client.post("/v1/chat/completions", json=body(QUESTION), headers=headers)
        step.observed(f"first   {describe(first)}")
        second = await client.post("/v1/chat/completions", json=body(QUESTION), headers=headers)
        step.observed(f"second  {describe(second)}")
        if second.headers.get("x-lcp-cache") != "hit":
            step.observed(
                "the cache is off — it changes which answer a caller gets, so it is a "
                "decision rather than a default. LCP_CACHE_ENABLED=true to see it."
            )


async def semantic_cache(client: httpx.AsyncClient, tokens: dict[str, str]) -> None:
    with Step(
        3,
        "A different question with the same meaning",
        "The exact cache cannot match this. The semantic cache can — and this is the only "
        "layer here that can be wrong, so it is off unless somebody turns it on.",
    ) as step:
        headers = {"authorization": f"Bearer {tokens['acme-prod']}"}
        response = await client.post("/v1/chat/completions", json=body(PARAPHRASE), headers=headers)
        step.observed(describe(response))
        if response.headers.get("x-lcp-cache") != "semantic":
            step.observed(
                "not served semantically. LCP_SEMANTIC_CACHE_ENABLED=true turns it on; the "
                "threshold of 0.95 was measured before the layer was built, and at that "
                "threshold roughly one near-miss in twenty is served wrongly."
            )
            step.observed(
                "against `make run-stub` this step cannot succeed however it is configured: "
                "the stub's embeddings are pseudo-random per text, so two different "
                "questions are near-orthogonal by construction. It needs a real embedding "
                "model, which means `make run`."
            )


async def policy_refusal(client: httpx.AsyncClient, tokens: dict[str, str]) -> None:
    with Step(
        4,
        "A model this credential may not use",
        "Refused by policy, before anything is spent. 403 and not 429: the call is not "
        "permitted, not deferred, and retrying will not help.",
    ) as step:
        response = await client.post(
            "/v1/chat/completions",
            json=body(QUESTION, model="qwen3.5:0.8b"),
            headers={"authorization": f"Bearer {tokens['smallco']}"},
        )
        step.observed(describe(response))


async def concurrency_refusal(client: httpx.AsyncClient, tokens: dict[str, str]) -> None:
    with Step(
        5,
        "One team asking for too much of the machine at once",
        "The example rules cap acme-batch at two in flight. A spend ceiling would not have "
        "stopped this: a neighbour feels queue occupancy, not budget.",
    ) as step:
        headers = {"authorization": f"Bearer {tokens['acme-batch']}"}
        burst = [
            client.post(
                "/v1/chat/completions",
                json=body(f"Burst request {n}. {QUESTION}", model="qwen3.5:0.8b"),
                headers=headers,
            )
            for n in range(8)
        ]
        responses = await asyncio.gather(*burst, return_exceptions=True)
        codes: dict[str, int] = {}
        for response in responses:
            key = "error" if isinstance(response, BaseException) else f"HTTP {response.status_code}"
            codes[key] = codes.get(key, 0) + 1
        step.observed(" ".join(f"{count}x {code}" for code, count in sorted(codes.items())))
        if "HTTP 429" not in codes:
            step.observed(
                "nothing was refused — either the burst finished faster than it filled, or "
                "no in-flight cap is configured for this principal."
            )


async def answerless(client: httpx.AsyncClient, tokens: dict[str, str]) -> None:
    with Step(
        6,
        "A budget too small for the model to answer within",
        "A reasoning model spends its cap thinking before it writes anything. The tokens "
        "are real and so is the charge, so this is counted rather than turned into an error.",
    ) as step:
        response = await client.post(
            "/v1/chat/completions",
            json=body(QUESTION, model="qwen3.5:0.8b", max_tokens=16),
            headers={"authorization": f"Bearer {tokens['acme-prod']}"},
        )
        step.observed(describe(response))
        if response.status_code == 200 and response.json()["choices"][0]["message"]["content"]:
            step.observed(
                "this one answered anyway. The stub backend returns a fixed answer whatever "
                "the cap says; against `make run` the cap lands inside a reasoning model's "
                "preamble and the answer comes back empty, billed, and counted as "
                "lcp_answerless_responses_total."
            )


async def main_async(steps: list) -> int:
    tokens = {s: token_for(s) for s in ("acme-prod", "acme-batch", "smallco")}
    async with httpx.AsyncClient(base_url=GATEWAY, timeout=120.0) as client:
        try:
            health = await client.get("/healthz")
            health.raise_for_status()
        except httpx.HTTPError as exc:
            print(f"no gateway at {GATEWAY}: {exc}\nStart one with: make run  (or make run-stub)")
            return 1

        print(f"\033[1mllm-control-plane — demonstration against {GATEWAY}\033[0m")
        print("Not a measurement. Nothing here is recorded and nothing should be quoted.")

        for step in steps:
            await step(client, tokens)

    print("\n\033[1mWhere to look now\033[0m")
    print(f"   {GATEWAY}/ops".ljust(38) + "what the traffic did, per tenant")
    print("   http://localhost:3300".ljust(38) + "the same thing as charts (make observe)")
    print(f"   {GATEWAY}/metrics".ljust(38) + "the raw series both are built on")
    return 0


STEPS = {
    "traffic": ordinary_traffic,
    "cache": exact_cache,
    "semantic": semantic_cache,
    "policy": policy_refusal,
    "concurrency": concurrency_refusal,
    "answerless": answerless,
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--only",
        choices=sorted(STEPS),
        action="append",
        help="run one step rather than all of them; repeatable",
    )
    args = parser.parse_args()
    chosen = [STEPS[name] for name in (args.only or STEPS)]
    return asyncio.run(main_async(chosen))


if __name__ == "__main__":
    raise SystemExit(main())
