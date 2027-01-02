"""STEP 11: load shedding, under a load that actually causes it.

Every user asks for the **expensive** model by name and consents to a downgrade.
That combination is the interesting one: a request that named its model is the
only kind shedding has to make a decision about, since one that named nothing
was already going wherever the router preferred.

Nothing here counts sheds. The locust process can see the ``x-lcp-shed`` header,
but a client-side tally of a server-side decision is a report rather than
evidence, and this project has already been burned once by trusting an in-process
counter over the state it claimed to describe. The summariser reads the
gateway's own metrics and its decision log instead.
"""

from __future__ import annotations

import os

from chat_user import StreamingChatUser
from common import GATEWAY_BASE, OLLAMA_BASE, warm_models
from locust import LoadTestShape, constant, events

# The pair the quality report covers. Both must be resident: shedding between
# two models means both are in VRAM at once, and on this host that is the whole
# reason the default backend set is not these two.
EXPENSIVE_MODEL = os.environ.get("LOADTEST_SHED_FROM", "phi3:mini")
CHEAP_MODEL = os.environ.get("LOADTEST_SHED_TO", "llama3.2:1b")


@events.test_start.add_listener
def _warm(environment, **_kwargs) -> None:
    print(
        f"[warmup] shed run: gateway={GATEWAY_BASE} backend={OLLAMA_BASE} "
        f"expensive={EXPENSIVE_MODEL} cheap={CHEAP_MODEL}",
        flush=True,
    )
    # Both, not just the one being asked for. Warming only the expensive model
    # would put the cheap model's cold load inside the first shed request and
    # report tens of seconds of disk read as the latency of shedding.
    warm_models(OLLAMA_BASE, [EXPENSIVE_MODEL, CHEAP_MODEL])


class ShedUser(StreamingChatUser):
    base_url = GATEWAY_BASE
    model = EXPENSIVE_MODEL
    label = os.environ.get("LOADTEST_LABEL", "shed")
    wait_time = constant(0)

    def _fire(self, name, start_time, elapsed_s, length, exc) -> None:
        super()._fire(name, start_time, elapsed_s, length, exc)
        # A second row per answering model, read from the response. The gateway's
        # counters named the cheap model for a whole campaign it never ran in.
        if exc is None and name.endswith(" total"):
            model = "+".join(sorted(self.answered_by)) or "unnamed"
            row = f"{self.label} answered-by {model}"
            super()._fire(row, start_time, elapsed_s, length, None)

    def auth_headers(self) -> dict:
        headers = {}
        token = os.environ.get("LOADTEST_TOKEN")
        if token:
            headers["Authorization"] = f"Bearer {token}"
        # Consent, on every request. Without it the gateway honours the named
        # model and the arm measures nothing -- which is the correct default and
        # exactly why the arm has to opt in explicitly.
        headers["x-lcp-allow-downgrade"] = "1"
        return headers


# "40:10,140:1" is ten users until 40 s, then one until 140 s: pressure has to end
# inside an arm for it to show a recovery. Overrides SHED_USERS and SHED_RUNTIME.
if STEPS := os.environ.get("LOADTEST_STEPS"):

    class StepLoad(LoadTestShape):
        steps = [tuple(map(int, step.split(":"))) for step in STEPS.split(",")]

        def tick(self) -> tuple[int, int] | None:
            for until, users in self.steps:
                if self.get_run_time() < until:
                    return users, 10
            return None
