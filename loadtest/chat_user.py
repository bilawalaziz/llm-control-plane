"""Base locust user that measures time-to-first-token separately from total latency.

Locust's built-in HttpUser records one number per request. For a streaming LLM
call that number is close to meaningless on its own: a response that starts in
80 ms and finishes in 3 s is a different product than one that starts in 2.9 s
and finishes in 3 s. So this user fires *two* request events per iteration:

    <name> total   -- request start until the last SSE chunk
    <name> ttft    -- request start until the first content token

Both land in the locust CSV with full percentiles, which is what the README
tables are built from.
"""

from __future__ import annotations

import random
import time

import requests
from common import MAX_TOKENS, PROMPTS, chat_payload, iter_sse_content, prompt_pool
from locust import User, task


class StreamingChatUser(User):
    """Abstract. Subclasses set ``base_url``, ``model`` and optionally ``auth_headers``."""

    abstract = True

    base_url: str = ""
    model: str = ""
    label: str = "chat"
    request_timeout: float = 300.0

    def on_start(self) -> None:
        self.session = requests.Session()
        self._rng = random.Random(id(self))
        # The prefix keeps two tenants on disjoint cache keys in a multi-tenant
        # run. Empty by default, so every existing locustfile is unaffected.
        prefix = getattr(self, "prompt_prefix", "")
        pool = prompt_pool()
        self._prompts = [f"[{prefix}] {p}" for p in pool] if prefix else pool

    def on_stop(self) -> None:
        self.session.close()

    def auth_headers(self) -> dict:
        return {}

    def pick_prompt(self) -> str:
        """Which prompt this iteration sends. **Override this, never the task.**

        Locust resolves tasks once, to the function object it finds decorated,
        and accumulates them across base classes. A subclass that overrides
        ``chat_completion`` without ``@task`` leaves the parent's method
        registered and its own never called; adding ``@task`` registers *both*
        and locust picks between them at random. One campaign lost a full run to
        the first of those before this hook existed.

        A subclass may also block here -- the coalescing campaign waits for its
        wave boundary -- or raise ``locust.exception.StopUser`` to retire the
        user cleanly when its workload is exhausted.
        """
        return self._rng.choice(self._prompts)

    def _fire(
        self, name: str, start_time: float, elapsed_s: float, length: int, exc: Exception | None
    ) -> None:
        self.environment.events.request.fire(
            request_type="POST",
            name=name,
            response_time=elapsed_s * 1000.0,
            response_length=length,
            exception=exc,
            context={},
            start_time=start_time,
            url=f"{self.base_url}/v1/chat/completions",
        )

    @task
    def chat_completion(self) -> None:
        prompt = self.pick_prompt()
        payload = chat_payload(self.model, prompt, stream=True)
        wall_start = time.time()
        started = time.perf_counter()
        ttft: float | None = None
        chars = 0
        self.answered_by: set[str] = set()
        try:
            resp = self.session.post(
                f"{self.base_url}/v1/chat/completions",
                json=payload,
                headers=self.auth_headers(),
                stream=True,
                timeout=self.request_timeout,
            )
            if resp.status_code != 200:
                body = resp.text[:200]
                raise RuntimeError(f"HTTP {resp.status_code}: {body}")
            for piece in iter_sse_content(resp, self.answered_by):
                if ttft is None:
                    ttft = time.perf_counter() - started
                chars += len(piece)
            total = time.perf_counter() - started
            if ttft is None:
                raise RuntimeError("stream produced no content tokens")
        except Exception as exc:  # noqa: BLE001 - locust wants the exception object
            total = time.perf_counter() - started
            self._fire(f"{self.label} total", wall_start, total, chars, exc)
            return

        self._fire(f"{self.label} total", wall_start, total, chars, None)
        self._fire(f"{self.label} ttft", wall_start, ttft, chars, None)


__all__ = ["StreamingChatUser", "MAX_TOKENS", "PROMPTS"]
