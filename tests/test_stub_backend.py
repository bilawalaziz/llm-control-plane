"""The test harness's own harness.

``StubBackend`` is session-scoped and mutable, which is the combination that
produces order-dependent suites: a knob one test sets is still set for the next,
so a test can fail only when run after a particular sibling, or -- much worse --
pass because the state it needed happened to be left behind by one.

``reset()`` is the single definition of a fresh stub. These tests enforce that
rather than trusting it, and they are written generically over the stub's
attributes so that a knob added later without a matching reset fails here instead
of surfacing as an unrelated flake.
"""

from __future__ import annotations

import copy

from .stub_backend import StubBackend


def _state(backend: StubBackend) -> dict:
    """Every piece of resettable state. Privates are the server plumbing.

    ``name`` is excluded because it identifies the instance rather than
    describing its behaviour; ``reset()`` must not rename a backend.
    """
    return {
        key: value
        for key, value in vars(backend).items()
        if not key.startswith("_") and key != "name"
    }


def _dirty(value):
    """A value distinguishable from ``value``, whatever type it is.

    Type-driven rather than a table of knob names, so this keeps working for
    knobs that do not exist yet -- which is the entire point of the test below.
    """
    if isinstance(value, bool):
        return not value
    if isinstance(value, int):
        return value + 7
    if isinstance(value, float):
        return value + 1.5
    if isinstance(value, str):
        return value + "-dirtied"
    if isinstance(value, list):
        return [*value, "dirtied"]
    if isinstance(value, dict):
        return {**value, "dirtied": True}
    # None, and the Exception slot. Only equality after reset matters.
    return "dirtied"


def test_reset_restores_every_piece_of_state():
    """The property the autouse fixture depends on, stated over all attributes.

    A knob that ``reset()`` forgets fails here at the moment it is added, rather
    than as an order-dependent failure in whichever test happens to run next.
    """
    backend = StubBackend("reset-probe")
    baseline = copy.deepcopy(_state(backend))

    for key, value in _state(backend).items():
        setattr(backend, key, _dirty(value))
    assert _state(backend) != baseline, "the mutation did not take; _dirty is broken"

    backend.reset()

    assert _state(backend) == baseline


def test_reset_leaves_the_name_alone():
    backend = StubBackend("named")
    backend.reset()
    assert backend.name == "named"


def test_reset_does_not_disturb_the_running_server():
    """The port is bound in ``__init__``; a reset must not move it.

    ``__init__`` calls ``reset()``, so this pins the ordering: state first, then
    the port, and nothing in reset touches the plumbing a live server holds.
    """
    backend = StubBackend("port-probe")
    before = backend.base_url
    backend.reset()
    assert backend.base_url == before


# -- and that the fixture actually applies it -------------------------------
#
# These two run in file order and are a pair: the first leaves the shared stub
# dirty, the second asserts it arrived clean. Order-dependent on purpose -- that
# is the failure mode being tested, and a single test cannot observe it.


def test_dirty_the_shared_stub_for_the_next_test(stub: StubBackend):
    stub.status_code = 503
    stub.first_chunk_delay = 0.7
    stub.finish_reason = "length"
    stub.tokens = ["leaked"]
    stub.prompt_tokens = 999


def test_the_shared_stub_arrives_clean(stub: StubBackend):
    assert stub.status_code == 200
    assert stub.first_chunk_delay == 0.0
    assert stub.finish_reason == "stop"
    # tokens and prompt_tokens were never in the fixture's hand-written list, so
    # before reset() became authoritative these two leaked into every test that
    # ran after one which set them.
    assert stub.tokens == ["Hello", " from", " the", " stub", " backend", "."]
    assert stub.prompt_tokens == 11
    assert stub.call_count == 0
