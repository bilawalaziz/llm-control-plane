"""Per-backend circuit breaker.

State machine: ``closed -> open -> half_open -> closed``.

The threshold counts **consecutive** failures, not a rate and not a single
event. Tripping on the first failure would make one unlucky timeout take a
healthy backend out of rotation, and under the queueing behaviour this project
measured that is a very easy way to turn a slow backend into a dead one. A
single success in the closed state resets the count.

``half_open`` admits a strictly limited number of probes. Reopening the gate to
full traffic to find out whether a backend has recovered is how a recovering
backend gets knocked over again.

Not every failure counts. A 4xx caused by a malformed request tells you nothing
about backend health; counting it would let one tenant's bad client trip the
breaker for everyone else. See ``counts_as_failure``.
"""

from __future__ import annotations

import logging
import time
from enum import StrEnum

from .metrics import BREAKER_STATE, BREAKER_TRIPS

log = logging.getLogger(__name__)


class State(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


_STATE_VALUE = {State.CLOSED: 0, State.HALF_OPEN: 1, State.OPEN: 2}


def counts_as_failure(kind: str) -> bool:
    """Is this failure evidence about the *backend*, or about the caller?

    Timeouts, connection errors and 5xx are backend evidence. A 429 is backend
    evidence too -- it is the backend saying it is out of capacity -- and it is
    handled by shedding rather than retrying elsewhere, but it still counts.
    A 4xx that is not 429 is the caller's problem and is ignored here.
    """
    if kind.startswith("http_"):
        try:
            status = int(kind.removeprefix("http_"))
        except ValueError:
            return True
        if status == 429:
            return True
        return status >= 500
    return True


class CircuitBreaker:
    """One breaker per backend. Not thread-safe; one event loop is assumed."""

    def __init__(
        self,
        name: str,
        *,
        failure_threshold: int = 5,
        open_seconds: float = 20.0,
        half_open_successes: int = 2,
        clock=time.monotonic,
    ) -> None:
        if failure_threshold < 1:
            raise ValueError("failure_threshold must be at least 1")
        self.name = name
        self.failure_threshold = failure_threshold
        self.open_seconds = open_seconds
        self.half_open_successes = half_open_successes
        self._clock = clock

        self._state = State.CLOSED
        self._consecutive_failures = 0
        self._half_open_successes = 0
        self._half_open_inflight = 0
        self._opened_at: float | None = None
        self._publish()

    # -- introspection --------------------------------------------------------

    @property
    def state(self) -> State:
        self._maybe_half_open()
        return self._state

    @property
    def consecutive_failures(self) -> int:
        return self._consecutive_failures

    # -- gate -----------------------------------------------------------------

    def allows_request(self) -> bool:
        """May a request be sent right now?"""
        self._maybe_half_open()
        if self._state is State.CLOSED:
            return True
        if self._state is State.OPEN:
            return False
        # half-open: admit only up to the probe budget, one at a time
        if self._half_open_inflight + self._half_open_successes >= self.half_open_successes:
            return False
        self._half_open_inflight += 1
        return True

    # -- outcomes -------------------------------------------------------------

    def record_success(self) -> None:
        if self._state is State.HALF_OPEN:
            self._half_open_inflight = max(0, self._half_open_inflight - 1)
            self._half_open_successes += 1
            if self._half_open_successes >= self.half_open_successes:
                self._close()
            return
        self._consecutive_failures = 0

    def record_failure(self) -> None:
        if self._state is State.HALF_OPEN:
            # A probe failed: the backend has not recovered. Straight back to
            # open with a fresh timer, no partial credit.
            self._half_open_inflight = max(0, self._half_open_inflight - 1)
            self._open()
            return
        self._consecutive_failures += 1
        if self._consecutive_failures >= self.failure_threshold:
            self._open()

    # -- transitions ----------------------------------------------------------

    def _maybe_half_open(self) -> None:
        if self._state is State.OPEN and self._opened_at is not None:
            if self._clock() - self._opened_at >= self.open_seconds:
                self._state = State.HALF_OPEN
                self._half_open_successes = 0
                self._half_open_inflight = 0
                log.info("breaker %s: open -> half_open", self.name)
                self._publish()

    def _open(self) -> None:
        was = self._state
        self._state = State.OPEN
        self._opened_at = self._clock()
        self._half_open_successes = 0
        self._half_open_inflight = 0
        if was is not State.OPEN:
            BREAKER_TRIPS.labels(backend=self.name).inc()
            log.warning(
                "breaker %s: %s -> open after %d consecutive failures",
                self.name,
                was.value,
                self._consecutive_failures,
            )
        self._publish()

    def _close(self) -> None:
        self._state = State.CLOSED
        self._consecutive_failures = 0
        self._half_open_successes = 0
        self._half_open_inflight = 0
        self._opened_at = None
        log.info("breaker %s: half_open -> closed", self.name)
        self._publish()

    def _publish(self) -> None:
        BREAKER_STATE.labels(backend=self.name).set(_STATE_VALUE[self._state])
