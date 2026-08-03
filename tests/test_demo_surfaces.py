"""The artefacts somebody imports, opens or clicks — held to the running app.

Everything checked here is a **copy of something else**: a spec exported from the
app, a request file naming its routes, a dashboard quoting its metric names. Each
one works the day it is written and rots silently afterwards, because nothing
executes it. These are the tests that execute them.

The repo already refuses documents that quote a suite size or cite a results
path that no longer exists (`test_repo_hygiene.py`). Same idea, aimed at the
things a stranger touches first.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from llm_control_plane.app import create_app
from llm_control_plane.config import Settings

ROOT = Path(__file__).resolve().parents[1]
OPENAPI = ROOT / "api" / "openapi.json"
HTTP_FILE = ROOT / "api" / "gateway.http"


def published_schema() -> dict:
    """The schema of an app with every optional surface **on**.

    Which must equal the schema with them off: `/ops` and `/admin` are registered
    with `include_in_schema=False`, so enabling them changes what the deployment
    serves and not what it publishes. Building it this way means the assertion
    below fails if that ever stops being true.
    """
    settings = Settings(ops_dashboard_enabled=True, admin_enabled=True, admin_token="not-a-secret")
    return create_app(settings).openapi()


# -- the exported spec -------------------------------------------------------


def test_the_committed_openapi_document_matches_the_app():
    """A spec file is a copy, and a copy with no owner goes stale.

    It exists so a client can be pointed at a file rather than at a gateway that
    has to be running first. `make openapi` regenerates it; this fails until that
    is run in the same commit as the change.
    """
    assert OPENAPI.exists(), "run: make openapi"
    committed = json.loads(OPENAPI.read_text())
    assert committed == published_schema(), (
        "api/openapi.json is out of date with the app. Run: make openapi"
    )


def test_the_operator_surfaces_are_absent_from_the_published_spec():
    """Enabling `/ops` and `/admin` must not publish them.

    A route that exists tells an unauthenticated prober what this deployment
    could be made to expose, and these two rewrite who may call what. The
    registration guard is tested in `test_admin_surface.py`; this pins the other
    half — that the document a stranger downloads never mentions them.
    """
    paths = published_schema()["paths"]
    assert not [p for p in paths if p.startswith(("/ops", "/admin"))]
    assert set(paths) == {"/healthz", "/metrics", "/v1/chat/completions"}


def test_the_chat_operation_documents_a_body_and_the_headers_that_explain_it():
    """Without this the published operation is a POST with nothing in it.

    The body is read as a raw `Request`, so FastAPI generates no schema and the
    default operation carried no example, no request body and no response
    headers — which is worse than publishing nothing, because it looks like a
    spec. `x-lcp-cache` is the one that matters: a caller who cannot tell a
    generated answer from a semantically-matched one cannot know when to
    distrust it.
    """
    operation = published_schema()["paths"]["/v1/chat/completions"]["post"]
    body = operation["requestBody"]["content"]["application/json"]
    assert body["examples"], "no example body: a client has nothing to send"
    assert "messages" in body["schema"]["properties"]

    ok = operation["responses"]["200"]
    assert set(ok["headers"]) >= {"x-lcp-cache", "x-trace-id"}
    assert ok["headers"]["x-lcp-cache"]["schema"]["enum"] == ["miss", "hit", "semantic"]

    # Every refusal a caller can provoke, with the envelope it arrives in.
    assert set(operation["responses"]) >= {"400", "401", "403", "404", "429"}
    assert (
        "error"
        in operation["responses"]["403"]["content"]["application/json"]["schema"]["properties"]
    )


# -- the request file --------------------------------------------------------


def http_file_requests() -> list[tuple[str, str]]:
    """(method, path) for every request in `api/gateway.http`."""
    pattern = re.compile(r"^(GET|POST|PUT|DELETE|PATCH)\s+\{\{baseUrl\}\}(\S*)", re.MULTILINE)
    return [(m.group(1), m.group(2)) for m in pattern.finditer(HTTP_FILE.read_text())]


def test_every_request_in_the_http_file_targets_a_route_this_app_serves():
    """The defect the ops page shipped with, aimed at the file a stranger opens.

    `ops_page.py` fetched a URL that resolved to a path no route served, and
    thirteen green tests never noticed because each of them requested the URL it
    wanted rather than the URL the page asked for. A request file is the same
    shape of problem: it is prose until something reads the paths out of it and
    checks them, and it names the operator surfaces, which only exist when they
    are enabled.
    """
    settings = Settings(ops_dashboard_enabled=True, admin_enabled=True, admin_token="not-a-secret")
    app = create_app(settings)
    # A concrete request matches a templated route: the file asks for
    # /ops/api/tenant/acme and the app serves /ops/api/tenant/{tenant_id}.
    served = [
        re.compile("^" + re.sub(r"\{[^}]+\}", "[^/]+", route.path) + "$") for route in app.routes
    ]

    requests = http_file_requests()
    assert requests, "no requests found — has the file's format changed?"

    missing = [
        f"{method} {path}"
        for method, path in requests
        if not any(pattern.match(path) for pattern in served)
    ]
    assert not missing, f"api/gateway.http asks for routes that do not exist: {missing}"


@pytest.mark.parametrize("variable", ["baseUrl", "token", "smallcoToken", "adminToken"])
def test_every_variable_the_http_file_uses_is_defined_in_it(variable: str):
    """A `{{token}}` with no `@token` above it sends the literal text.

    Which arrives as an unparseable credential and comes back 401, and reads to
    whoever is trying the file as the gateway being broken.
    """
    text = HTTP_FILE.read_text()
    assert re.search(rf"^@{variable}\s*=", text, re.MULTILINE), f"@{variable} is never defined"


def test_the_http_file_defines_nothing_it_does_not_use():
    """The inverse, and the one that rots: a variable left behind after an edit."""
    text = HTTP_FILE.read_text()
    defined = set(re.findall(r"^@(\w+)\s*=", text, re.MULTILINE))
    used = set(re.findall(r"\{\{(\w+)\}\}", text))
    assert defined <= used, f"defined but never used: {sorted(defined - used)}"
