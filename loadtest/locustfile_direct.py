"""STEP 1 (the gate): baseline load test against the model backend directly.

No gateway is in the path. This file exists so that every later claim about
proxy overhead is a difference against a number that was actually measured,
not against an assumption.

Run it with ``loadtest/run_direct.sh``; the raw output is committed under
``loadtest/results/``.
"""

from __future__ import annotations

import os

from locust import constant, events

from chat_user import StreamingChatUser
from common import DIRECT_MODEL, OLLAMA_BASE, warm_models


@events.test_start.add_listener
def _warm(environment, **_kwargs) -> None:
    """Load the model into VRAM before the first sample is taken.

    A cold call to llama3.2:1b on this host has been measured at 54.5 s, and a
    warm one at ~0.6 s. Skipping this step would make the p95 a measurement of
    disk-to-VRAM transfer.
    """
    print(f"[warmup] direct baseline against {OLLAMA_BASE}, model={DIRECT_MODEL}", flush=True)
    warm_models(OLLAMA_BASE, [DIRECT_MODEL])


class DirectOllamaUser(StreamingChatUser):
    """Streams from Ollama's OpenAI-compatible endpoint with nothing in between."""

    base_url = OLLAMA_BASE
    model = DIRECT_MODEL
    label = os.environ.get("LOADTEST_LABEL", "direct")
    wait_time = constant(0)  # closed-loop: think time would hide the queueing effect
