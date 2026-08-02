"""An MCP server over the gateway's own admin and ops surfaces.

**It is an HTTP client, not a second copy of the logic.** Every tool here calls
an endpoint the panel already calls. A server that reached into the process
directly would be a second door onto the same room, with its own lock: two
authorization paths to keep in step, two validation paths, and two places a write
can happen. There is one of each, and this is a caller of it.

That has a cost worth stating: the server has to be pointed at a running gateway
and cannot answer anything while it is down. The alternative — importing the
config and evaluating locally — would answer questions about *a* configuration
rather than about the one deciding traffic, which is the distinction
`/admin/api/state` exists to make.

**`simulate_decision` is the one worth having in an agent's hands.** It answers
"would this call be permitted" without making it, which is otherwise only
answerable by trying — and trying spends quota, occupies a slot, and writes a
refusal into the decision log that somebody has to interpret later.

**Reads need no credential; writes need `LCP_ADMIN_TOKEN`.** The write tools
refuse locally when it is unset rather than sending a document to a gateway that
will refuse it, so an agent gets told what is missing instead of receiving a 503
about a variable it cannot see. The refusal mirrors the HTTP surface exactly;
this is a nicer message for the same rule, not a second rule.

The `mcp` package is an **optional extra** (`pip install -e '.[mcp]'`), and it is
imported inside ``build_server`` rather than at module scope. Everything above
that line is plain ``httpx`` and is exercised by the suite against a live
gateway; the gateway's own runtime dependencies are unchanged by any of this.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass

import httpx

log = logging.getLogger(__name__)

DEFAULT_GATEWAY_URL = "http://127.0.0.1:8080"

# The names registered as MCP tools, in the order they are useful. Listed rather
# than discovered by reflection so that adding a method to ``AdminTools`` is not
# the same thing as publishing it -- and so a test can hold the two in step.
TOOL_NAMES = (
    "list_principals",
    "get_principal",
    "list_policy_rules",
    "get_policy_rule",
    "simulate_decision",
    "tenant_snapshot",
    "validate_config",
    "apply_config",
)

# Which of those write. Kept as data because it decides both the token check and
# what the documentation claims, and those two disagreeing is how a tool ends up
# documented as read-only while writing.
WRITE_TOOLS = frozenset({"apply_config"})


class GatewayUnreachable(Exception):
    """The gateway did not answer. Every tool here needs one running."""


class GatewayRefused(Exception):
    """The gateway answered, and the answer was no."""


class TokenMissing(Exception):
    """A write was attempted with no operator token configured."""


@dataclass(frozen=True)
class Gateway:
    """Where the gateway is and what credential to present to it.

    A client is created per call rather than held open. The call volume here is
    an operator asking questions, not a request path, and a long-lived client
    would need a lifecycle that this process -- started and stopped by whatever
    launched the stdio transport -- has nowhere sensible to put.
    """

    base_url: str = DEFAULT_GATEWAY_URL
    token: str = ""
    timeout: float = 10.0

    @classmethod
    def from_env(cls) -> Gateway:
        """`LCP_MCP_GATEWAY_URL` and `LCP_ADMIN_TOKEN`.

        The token shares the gateway's own variable name deliberately: it is the
        same secret, and giving it a second name here would invite a deployment
        where the two drift and every write fails with a message about the one
        that is set.
        """
        return cls(
            base_url=(os.environ.get("LCP_MCP_GATEWAY_URL") or DEFAULT_GATEWAY_URL).rstrip("/"),
            token=os.environ.get("LCP_ADMIN_TOKEN") or "",
        )

    async def get(self, path: str, params: dict | None = None) -> dict:
        return await self._call("GET", path, params=params)

    async def post(self, path: str, body: dict, *, authorised: bool = False) -> dict:
        return await self._call("POST", path, body=body, authorised=authorised)

    async def _call(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        body: dict | None = None,
        authorised: bool = False,
    ) -> dict:
        headers = {"Authorization": f"Bearer {self.token}"} if authorised else {}
        try:
            async with httpx.AsyncClient(base_url=self.base_url, timeout=self.timeout) as client:
                response = await client.request(
                    method, path, params=params, json=body, headers=headers
                )
        except httpx.HTTPError as exc:
            raise GatewayUnreachable(
                f"could not reach the gateway at {self.base_url}: {exc}. "
                f"Set LCP_MCP_GATEWAY_URL if it is somewhere else."
            ) from exc

        if response.status_code == 404:
            # The surfaces this server needs are both off by default, and a bare
            # "404" sends somebody looking for a typo in a URL they did not
            # write. Name the switch instead.
            raise GatewayRefused(
                f"the gateway has no {path}. The admin and ops surfaces are off by "
                f"default: set LCP_ADMIN_ENABLED=true and, for tenant_snapshot, "
                f"LCP_OPS_DASHBOARD_ENABLED=true."
            )
        if response.status_code >= 400:
            raise GatewayRefused(f"{response.status_code}: {_message(response)}")
        return response.json()


def _message(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return response.text.strip() or response.reason_phrase
    if isinstance(payload, dict) and isinstance(payload.get("error"), str):
        return payload["error"]
    return str(payload)


class AdminTools:
    """The tool implementations, as methods so the wiring can register them bound.

    Each takes and returns plain JSON-able values. They are ordinary coroutines
    with no MCP types in their signatures, which is what lets the suite call them
    against a live gateway without a transport in the way -- an MCP server tested
    only through stdio is a test of the transport.
    """

    def __init__(self, gateway: Gateway) -> None:
        self.gateway = gateway

    # -- reads ---------------------------------------------------------------

    async def list_principals(self) -> dict:
        """Every credential the gateway is currently enforcing, with its entitlements.

        This is the running configuration, not the file. They differ exactly when
        somebody edited the file without applying it, which is the case where
        being told the wrong one matters.
        """
        state = await self.gateway.get("/admin/api/state")
        return {"principals": state["principals"], "models_served": state["models"]}

    async def get_principal(self, subject: str) -> dict:
        """One credential's entitlements.

        An unknown subject is answered, not raised, and the answer lists the
        subjects that do exist. "No such principal" plus the alternatives is one
        round trip; an error is two, and the second one is `list_principals`.
        """
        state = await self.gateway.get("/admin/api/state")
        for principal in state["principals"]:
            if principal["subject"] == subject:
                return {"found": True, "principal": principal}
        return {
            "found": False,
            "subject": subject,
            "known_subjects": [p["subject"] for p in state["principals"]],
        }

    async def list_policy_rules(self) -> dict:
        """The policy rules in force, in file order — which is the order they are
        evaluated in, and the only place order matters (see `Constraints.tighten`).

        `policy_active` false means there is no policy document and the
        per-principal `allowed_models` list is deciding instead. That is not "no
        rules"; it is a different source of truth, and a caller reading an empty
        list as "everything is permitted" would have it backwards.
        """
        state = await self.gateway.get("/admin/api/state")
        return {
            "policy_active": state["policy_active"],
            "rules": state["rules"],
            "source": (
                "config/policy.yaml"
                if state["policy_active"]
                else "the per-principal allowed_models list in config/principals.json"
            ),
        }

    async def get_policy_rule(self, rule_id: str) -> dict:
        """One rule by id. Unknown ids list the ids that exist, as `get_principal` does."""
        state = await self.gateway.get("/admin/api/state")
        for rule in state["rules"]:
            if rule.get("id") == rule_id:
                return {"found": True, "rule": rule}
        return {
            "found": False,
            "rule_id": rule_id,
            "known_rule_ids": [rule.get("id") for rule in state["rules"]],
        }

    async def simulate_decision(
        self, subject: str, model: str, on_behalf_of: str | None = None
    ) -> dict:
        """Would this call be permitted? Answered without making it.

        Returns the verdict, the stage that decided it (`auth`, `policy`,
        `routing` or `allowed`), and the ceilings that would be enforced.
        `on_behalf_of` simulates an agent acting for a user: delegation only ever
        subtracts, so it can turn an allow into a deny and never the reverse.

        **Quota, rate and concurrency are not simulated.** They depend on what the
        tenant has already spent and is already running, so they are true for a
        moment rather than properties of the configuration — and "permitted"
        followed by a 429 is worse than no answer. What this decides is the part
        that is a property of the rules.
        """
        return await self.gateway.post(
            "/admin/api/simulate",
            {"subject": subject, "model": model, "on_behalf_of": on_behalf_of},
        )

    async def tenant_snapshot(self, tenant_id: str, window_minutes: int | None = None) -> dict:
        """One tenant's recent traffic: outcomes by reason, models, spend, in-flight.

        Needs `LCP_OPS_DASHBOARD_ENABLED`, which is a separate switch from the
        admin surface because reading every tenant's spend and rewriting every
        tenant's entitlements are not the same risk.

        `known: false` means no credential in the running configuration carries
        that tenant — different from a tenant that simply sent nothing, and the
        panels look identical either way.
        """
        params = {"window": window_minutes} if window_minutes is not None else None
        return await self.gateway.get(f"/ops/api/tenant/{tenant_id}", params=params)

    async def validate_config(
        self, policy: str | None = None, principals: str | None = None
    ) -> dict:
        """What a proposed configuration would change. Writes nothing, needs no token.

        Omit a document to leave that file alone — which is not the same as
        sending an empty string, and an empty principal store is refused because
        it locks every caller out.

        The answer carries the errors, a unified diff against the file, and the
        impact table: every (subject, model) pair whose verdict would move, and
        every entitlement field that would change. Call this before `apply_config`
        every time; it is the whole reason this surface is not a text editor.
        """
        return await self.gateway.post("/admin/api/validate", _documents(policy, principals))

    # -- the write -----------------------------------------------------------

    async def apply_config(self, policy: str | None = None, principals: str | None = None) -> dict:
        """Write the changed documents and reload the gateway from what was written.

        **This edits files in the deployment's working tree.** `config/policy.yaml`
        is meant to be committed, so an apply leaves it dirty and wanting a commit
        — that is the point of keeping the rules in git rather than a database.
        The previous contents are kept beside it as a timestamped `.bak`.

        Refuses locally when no operator token is configured, rather than sending
        the documents to a gateway that will refuse them.
        """
        self._require_token("apply_config")
        return await self.gateway.post(
            "/admin/api/apply", _documents(policy, principals), authorised=True
        )

    def _require_token(self, tool: str) -> None:
        if not self.gateway.token:
            raise TokenMissing(
                f"{tool} writes configuration and no operator token is set. "
                f"Export LCP_ADMIN_TOKEN with the value the gateway was started "
                f"with. Reads and validate_config need no token."
            )


def _documents(policy: str | None, principals: str | None) -> dict:
    """Only the documents actually supplied.

    A key present with a null value and a key absent mean the same thing to the
    gateway, but sending nulls makes the request body claim to be about both
    files when it is about one.
    """
    body: dict[str, str] = {}
    if policy is not None:
        body["policy"] = policy
    if principals is not None:
        body["principals"] = principals
    return body


def build_server(gateway: Gateway | None = None):
    """Wire the tools onto an MCP server.

    The only part of this module that imports ``mcp``, and it is deliberately
    thin: it registers the bound methods named in ``TOOL_NAMES`` and does nothing
    else. The server derives each tool's schema from the method signature and its
    description from the docstring, so there is no second copy of either to keep
    in step.

    ``mcp.server.mcpserver.MCPServer`` is the **2.x** entry point. 1.x called it
    ``mcp.server.fastmcp.FastMCP``, and that name does not exist anywhere in 2.0
    — so this is written against one API and the extra is pinned to match, rather
    than shimming two versions when only one is ever run here. This was written
    against the 1.x name first and raised ``ModuleNotFoundError`` the first time
    it was actually constructed, which is the whole argument for installing the
    extra and calling it rather than trusting the import to be right.
    """
    try:
        from mcp.server.mcpserver import MCPServer
    except ModuleNotFoundError as exc:  # pragma: no cover - depends on an extra
        raise ModuleNotFoundError(
            "the MCP server needs the 'mcp' extra (mcp>=2.0): pip install -e '.[mcp]'"
        ) from exc

    tools = AdminTools(gateway or Gateway.from_env())
    server = MCPServer(
        name="llm-control-plane",
        instructions=(
            "Inspect and change an LLM gateway's policy and entitlements. "
            "simulate_decision answers whether a call would be permitted without "
            "making it. Call validate_config before apply_config: apply writes "
            "files in the deployment's working tree."
        ),
    )
    for name in TOOL_NAMES:
        server.add_tool(getattr(tools, name), name=name)
    return server


def main() -> None:  # pragma: no cover - the transport, not the tools
    """Run over stdio. `python -m llm_control_plane.mcp_server`."""
    logging.basicConfig(level=logging.WARNING)
    gateway = Gateway.from_env()
    log.warning(
        "llm-control-plane MCP server: gateway=%s, writes %s",
        gateway.base_url,
        "enabled" if gateway.token else "disabled (LCP_ADMIN_TOKEN is unset)",
    )
    build_server(gateway).run()


if __name__ == "__main__":  # pragma: no cover
    main()
