# The MCP server

Eight tools over the gateway's own admin and ops surfaces, so an agent can ask
what the rules are, what a call *would* be permitted to do, and — with the
operator token — change them.

Part of the [llm-control-plane](../README.md) measurement write-up.

---

### It is an HTTP client, not a second copy

Every tool calls an endpoint the admin panel already calls. A server that reached
into the process directly would be a second door onto the same room with its own
lock: two authorization paths to keep in step, two validation paths, and two
places a write can happen. There is one of each, and this is a caller of it.

The cost is worth stating rather than hiding: **the server answers nothing while
the gateway is down**, and it has to be pointed at one. The alternative — loading
`config/policy.yaml` and evaluating locally — would answer questions about *a*
configuration rather than about the one deciding traffic, and those differ exactly
when somebody has edited a file without applying it. That is the distinction
[`/admin/api/state`](admin.md) exists to make, and it would be thrown away by an
implementation that read files.

### The tools

| | |
|---|---|
| `list_principals` | every credential being enforced, with its entitlements |
| `get_principal` | one credential; an unknown subject comes back with the subjects that exist |
| `list_policy_rules` | the rules in force, in evaluation order, and which source is deciding |
| `get_policy_rule` | one rule by id, same treatment for unknown ids |
| `simulate_decision` | **would this call be permitted** — without making it |
| `tenant_snapshot` | one tenant's recent outcomes, models, spend and in-flight |
| `validate_config` | what a proposed change would do; writes nothing, needs no token |
| `apply_config` | write the changed documents and reload — **needs the token** |

`TOOL_NAMES` is the published list and a test holds it against the class in both
directions. The interesting direction is the second: a method that exists and is
*not* published fails silently — written, tested, documented, and never visible
to an agent. That is the same shape as a hook file committed while nothing
referenced it, which this repo has already done once.

### `simulate_decision` is the one worth having

```
simulate_decision(subject="acme-batch", model="phi3:mini")
  -> allowed: false, stage: "policy",
     reason: "no rule permits subject 'acme-batch' to use model 'phi3:mini'"
```

Otherwise that question is only answerable by *trying*, and trying spends quota,
occupies a concurrency slot, and writes a refusal into the decision log that
somebody has to interpret later.

**Every refusal names the stage that produced it** — `auth`, `policy`, `routing`,
or `allowed` — because those are fixed in three different files and a refusal
reported at the wrong stage sends somebody to the wrong one. The `routing` case
is the one that would otherwise be reported as success: a rule can permit a model
no enabled backend serves, and answering "allowed" there is true of the policy and
false of the call, which wastes the most time because the rules look right.

**Ceilings come back as enforced**, folding in the service-wide cap and the
service defaults, so a rule saying 1024 under a 512 cap reports 512.

`on_behalf_of` simulates an agent acting for a user. Delegation is evaluated as
the intersection of two independent decisions, so it can turn an allow into a deny
and never the reverse — including the cross-tenant case, which is refused at
`auth` before policy is consulted. An agent that assumed `act` was free would
otherwise find out in production.

**Quota, rate and concurrency are deliberately not simulated.** They depend on
what the tenant has already spent and is already running, so the answer would be
true for a moment rather than a property of the configuration — and an agent told
"permitted" that then gets a 429 has been told something worse than nothing.

### Reads are open; the write is not

`LCP_ADMIN_TOKEN` is the same secret the gateway was started with, sharing the
variable name deliberately: giving it a second name here invites a deployment
where the two drift and every write fails with a message about the one that is
set.

`apply_config` **refuses locally** when the token is unset, rather than sending
the documents to a gateway that will answer 503 about a variable the agent cannot
see. That is the same rule as the HTTP surface stated better, not a second rule.

Handing an agent this server with no token is a sensible configuration: every read
and `validate_config` work, and `apply_config` is the only thing that stops.

### Errors say which switch is off

Both surfaces are off by default, so `404` is the expected state of a fresh
deployment rather than a fault — and a bare "not found" sends somebody looking for
a typo in a URL they did not write. The refusal names `LCP_ADMIN_ENABLED` and,
for `tenant_snapshot`, `LCP_OPS_DASHBOARD_ENABLED`. An unreachable gateway reports
the address it tried and the variable that sets it.

### Installing and registering it

```bash
pip install -e '.[mcp]'          # the gateway's runtime dependencies are unchanged
cp .mcp.json.example .mcp.json   # then fill in the token, or leave it out
```

Start the gateway with `LCP_ADMIN_ENABLED=true` (and
`LCP_OPS_DASHBOARD_ENABLED=true` for `tenant_snapshot`). Transport is stdio:
`python -m llm_control_plane.mcp_server`.

**`mcp` is an extra rather than a dependency** because nothing in the request path
imports it, and a deployment that does not want an agent-facing surface should not
be installing one. It is pinned to **2.x**: 1.x called the server class
`mcp.server.fastmcp.FastMCP`, that name does not exist anywhere in 2.0, and this
is written against one of them rather than shimming both.

That pin was earned rather than looked up. `build_server` was written against the
1.x name, passed review, and raised `ModuleNotFoundError` the first time it was
actually constructed — the undeclared-name failure class again, hiding inside an
import in a rarely-run function. The test that covers it now builds a real server
and lists its tools, and skips when the extra is absent.

### How it is tested

The tools are called as ordinary coroutines against a live gateway, not through
stdio. **An MCP server exercised only through its transport is a test of the
transport** — it would pass with every tool returning the wrong thing, as long as
it returned it in the right envelope.

The load-bearing check puts both a permitted and a refused pair to
`simulate_decision` *and* to `/v1/chat/completions`, and requires the two to
agree. A preview composed from the same primitives as the request path can still
be composed wrongly, and only the real endpoint can say so.
