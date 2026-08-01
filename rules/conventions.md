# Conventions used in this codebase

- **Comments explain the decision, not the mechanism.** Nearly every non-obvious
  line carries why it is that way and what broke when it was not. Match that
  density; a change with no rationale reads as an accident here.
- **Redis operations that check-then-act are one registered Lua script**
  (`quota.py`, `ratelimit.py`, `concurrency.py`, `cache.py`). Two round trips
  race across workers. Follow the `register_script` idiom rather than adding a
  new pattern.
- **Fail closed on policy, fail open on limiters.** Losing the policy engine must
  deny; losing a limiter should cost isolation, not availability. Both directions
  are deliberate and are stated where they are implemented.
- **Every terminal path writes exactly one decision row**, including refusals —
  a denied request is the one you will later be asked to explain.
- **The streaming teardown performs no awaits.** `run_stream`'s `finally` runs as
  the request scope is torn down, and on a client disconnect that scope is
  already cancelled, so the first `await` raises immediately and takes every
  statement after it. Work goes on a detached task (`_detach`), and only
  `finish` — which suspends nowhere — is awaited, last. This cost the decision
  log every disconnected request once already.
- **Tests are named as the behaviour they pin**, and their docstrings say what
  breaks without them. Integration tests run a real uvicorn on a real port; an
  in-process ASGI transport buffers responses and would make the no-buffering
  test quietly meaningless.
- **A test that passes on the broken code says so in its docstring.**
  `test_a_streaming_answer_reaches_the_index` and
  `test_a_client_that_hangs_up_still_gives_its_slot_back` both do. They pin
  properties that hold by accident of ordering, which is worth doing as long as
  the accident is named.
- **`StubBackend.reset()` is authoritative.** Add new stub state there, never
  only in `__init__`; `tests/test_stub_backend.py` enforces it.
