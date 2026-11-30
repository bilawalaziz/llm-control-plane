# Documentation

Two kinds of document: how the gateway is built, and what measuring it found.
Start with [demo.md](demo.md) if you would rather see it running first.

## The system

| | |
|---|---|
| [demo.md](demo.md) | Five minutes from a clone to a gateway answering requests with every decision visible — and the two things the no-GPU path cannot show |
| [architecture.md](architecture.md) | Components, the request path stage by stage, failure semantics, the decision-log schema, the HTTP contract |
| [design.md](design.md) | The decisions that could have gone the other way, why each went this way, and what it costs |
| [workflow.md](workflow.md) | Setup, the gate, adding a capability, running a measurement, agent tooling |
| [admin.md](admin.md) | The write side of the operator surface: it writes the file, and says what the file would do before you commit to it |
| [mcp.md](mcp.md) | The same surface as MCP tools, so an agent can ask whether a call would be permitted without making it |

## The campaigns

Every number in the [README](../README.md) comes from one of these, and each
write-up links the committed raw output it was read from — including the runs
that were thrown away.

| | |
|---|---|
| [overhead.md](overhead.md) | What the gateway costs: ~10 ms, visible only at concurrency 1, resolved per stage because end-to-end could not see it |
| [caching.md](caching.md) | About two orders of magnitude of throughput swing on the same hardware, and why that is a statement about queueing rather than about caches |
| [semantic.md](semantic.md) | Threshold measured *before* the layer was built; paraphrases and adversarial near-misses overlap almost entirely |
| [coalescing.md](coalescing.md) | The window the cache cannot cover: the two layers are disjoint, and together they make cost stop depending on arrival timing |
| [isolation.md](isolation.md) | A spend ceiling does not buy latency isolation; three limits, three different resources |
| [shedding.md](shedding.md) | Built, and refuses to arm: three candidate pairs against a tolerance fixed before any run |
| [policy.md](policy.md) | Evaluation cost swept against rule count — about 0.03–0.06 ms for up to 100 rules |
| [ops.md](ops.md) | The read-side view, why it is off by default, and why it marks its own snapshot partial |

Read [Honesty of these numbers](../README.md#honesty-of-these-numbers) before
quoting any of them. The hardware is laptop-class and shared, and cost is
modelled rather than billed.
