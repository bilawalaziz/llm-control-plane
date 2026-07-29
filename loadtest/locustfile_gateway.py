"""STEP 2: the same load test, through the gateway.

Identical model, identical prompts, identical ``max_tokens`` as
``locustfile_direct.py``. The only difference in the path is the proxy, so the
difference in the numbers is the proxy's cost. Warming still goes straight to
Ollama -- warming through the gateway would work too, but it would put the
gateway's own cold-start (first connection, first tiktoken load) inside the
warm-up rather than inside the measurement, which would flatter it.
"""

from __future__ import annotations

import os

from chat_user import StreamingChatUser
from common import DIRECT_MODEL, GATEWAY_BASE, OLLAMA_BASE, warm_models
from locust import constant, events


@events.test_start.add_listener
def _warm(environment, **_kwargs) -> None:
    print(
        f"[warmup] gateway run: gateway={GATEWAY_BASE} backend={OLLAMA_BASE} "
        f"model={DIRECT_MODEL}",
        flush=True,
    )
    warm_models(OLLAMA_BASE, [DIRECT_MODEL])


class GatewayUser(StreamingChatUser):
    base_url = GATEWAY_BASE
    model = DIRECT_MODEL
    label = os.environ.get("LOADTEST_LABEL", "gateway")
    wait_time = constant(0)

    def auth_headers(self) -> dict:
        token = os.environ.get("LOADTEST_TOKEN")
        return {"Authorization": f"Bearer {token}"} if token else {}
