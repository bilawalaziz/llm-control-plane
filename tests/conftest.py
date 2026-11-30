"""Shared fixtures.

The gateway under test runs in a **real uvicorn server on a real port**, and so
does the stub backend it proxies to. An in-process ASGI transport was tried
first and rejected: ``httpx.ASGITransport`` collects the whole response before
returning it, which makes every streaming response look buffered and would have
made the no-buffering test either impossible or, worse, quietly meaningless.

The decision log is read back through a separate engine created on the test's
own event loop, because the gateway's engine belongs to the server thread's loop
and asyncpg connections are not portable between loops.
"""

from __future__ import annotations

import os
import socket
import threading
import time
from collections.abc import AsyncIterator, Iterator

import httpx
import pytest
import pytest_asyncio
import uvicorn
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine

from llm_control_plane.config import BackendSpec, Settings
from llm_control_plane.db import decision_log

from .stub_backend import StubBackend

TEST_DATABASE_URL = os.environ.get(
    "LCP_TEST_DATABASE_URL", "postgresql+asyncpg://lcp:lcp@localhost:5433/lcp"
)

# The suite must not read the working copy's own configuration. `Settings`
# defaults `policy_file` to `config/policy.yaml` and `principals_file` to
# `config/principals.json`, and most tests construct `Settings(...)` without
# naming either -- so every gateway under test was loading whatever the developer
# happened to have on disk. That was hermetic only because nothing created those
# files: the day a `make config` target did,
# `test_request_within_quota_is_admitted_with_headers` returned 403 instead of
# 200, because the example rules say nothing about a subject called `rich`.
#
# Pointed at a path that deliberately does not exist, which is the documented
# "no policy file" behaviour: fall back to each principal's own allow-list. A
# test that wants rules still passes `policy_file=` explicitly, and a constructor
# argument beats the environment in pydantic-settings.
#
# Only the policy file. `principals_file` has the same shape of problem, but
# `load_principals` *raises* when auth is required and the file is missing, so
# redirecting it would trade a silent dependency for a loud one in tests that
# already pass their own store.
os.environ.setdefault("LCP_POLICY_FILE", "tests/does-not-exist-policy.yaml")

# Most tests build a gateway with auth on and the default secret, which startup
# refuses without this. The tests of that refusal pass `allow_dev_jwt_secret`
# explicitly.
os.environ.setdefault("LCP_ALLOW_DEV_JWT_SECRET", "true")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class ThreadedServer:
    """Run an ASGI app under uvicorn in a background thread."""

    def __init__(self, app, port: int | None = None) -> None:
        self.port = port or free_port()
        self._config = uvicorn.Config(
            app, host="127.0.0.1", port=self.port, log_level="error", access_log=False
        )
        self._server = uvicorn.Server(self._config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        self._thread.start()
        deadline = time.time() + 30
        while time.time() < deadline:
            if self._server.started:
                return
            time.sleep(0.02)
        raise RuntimeError("gateway did not start")

    def stop(self) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=15)


@pytest.fixture(scope="session")
def stub() -> Iterator[StubBackend]:
    backend = StubBackend("stub")
    backend.start()
    try:
        yield backend
    finally:
        backend.stop()


@pytest.fixture(scope="session")
def stub_b() -> Iterator[StubBackend]:
    """A second backend, for failover tests."""
    backend = StubBackend("stub-b")
    backend.start()
    try:
        yield backend
    finally:
        backend.stop()


@pytest.fixture(autouse=True)
def _reset_stubs(stub: StubBackend, stub_b: StubBackend) -> None:
    """Hand every test a stub in its constructed state.

    ``reset()`` is the only mechanism, deliberately. This fixture used to re-list
    the knobs itself, which made the list of things that get cleaned a second,
    silently divergent copy: a knob added to the stub and not added here leaked
    across tests, and because the stubs are session-scoped the symptom is a test
    that only fails when run after a particular sibling. ``tokens`` and
    ``prompt_tokens`` were never in the old list at all.
    """
    for backend in (stub, stub_b):
        backend.reset()


@pytest.fixture
def settings() -> Settings:
    """Baseline settings for tests that are not about auth.

    Every field that matters is set explicitly rather than inherited from the
    ambient environment, so the suite behaves the same on a machine with a .env
    file as on one without.
    """
    return Settings(
        database_url=TEST_DATABASE_URL,
        enabled_backends="cheap",
        auth_required=False,
    )


def spec_for(backend: StubBackend, name: str, **kwargs) -> BackendSpec:
    defaults = {
        "model": "stub-model",
        "tier": "cheap",
        "quality": 1,
        "timeout_s": 10.0,
        "connect_timeout_s": 2.0,
    }
    defaults.update(kwargs)
    return BackendSpec(name=name, base_url=backend.base_url, **defaults)


@pytest.fixture
def stub_spec(stub: StubBackend) -> BackendSpec:
    return spec_for(stub, "stub")


@pytest_asyncio.fixture
async def gateway(settings: Settings, stub_spec: BackendSpec) -> AsyncIterator:
    """(httpx client bound to a live gateway, the app object)."""
    async for item in make_gateway(settings, [stub_spec]):
        yield item


async def make_gateway(settings: Settings, backends: list[BackendSpec], **kwargs):
    """Start a gateway on a real port. ``kwargs`` are forwarded to ``create_app``."""
    from llm_control_plane.app import create_app

    app = create_app(settings, backends=backends, **kwargs)
    server = ThreadedServer(app)
    server.start()
    try:
        async with httpx.AsyncClient(base_url=server.base_url, timeout=60.0) as client:
            yield client, app
    finally:
        server.stop()


@pytest_asyncio.fixture
async def db_reader() -> AsyncIterator:
    """Read the decision log on the test's own event loop."""
    engine = create_async_engine(TEST_DATABASE_URL)

    async def read(trace_id: str, *, expect: int = 1, timeout: float = 5.0) -> list[dict]:
        """Poll for the row(s). The decision log is written by a background worker,
        so 'not there yet' is a normal transient state rather than a failure."""
        import asyncio

        deadline = time.monotonic() + timeout
        rows: list[dict] = []
        while True:
            async with engine.connect() as conn:
                result = await conn.execute(
                    select(decision_log).where(decision_log.c.trace_id == trace_id)
                )
                rows = [dict(row._mapping) for row in result]
            if len(rows) >= expect or time.monotonic() > deadline:
                return rows
            await asyncio.sleep(0.05)

    try:
        yield read
    finally:
        await engine.dispose()


@pytest.fixture(autouse=True)
def _clear_response_cache():
    """Drop cached answers between tests.

    Redis outlives the test process, so without this the suite passes on a clean
    Redis and fails on the second run: a request the test expects to reach the
    backend is served from an entry a previous run stored. A suite that is only
    green the first time is not green.
    """
    import subprocess

    def flush() -> None:
        subprocess.run(
            [
                "docker",
                "exec",
                "lcp-redis",
                "sh",
                "-c",
                "redis-cli --scan --pattern 'lcp:cache:*' | xargs -r redis-cli del",
            ],
            capture_output=True,
            check=False,
        )

    flush()
    yield
    flush()
