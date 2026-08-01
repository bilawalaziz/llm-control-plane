"""Turn the cache campaign's Prometheus scrapes into a table.

Reads the counters rather than locust's view, because locust cannot tell a hit
from a miss -- both are HTTP 200 with a well-formed body. The distinction only
exists inside the gateway.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path


def scrape(path: Path) -> dict[str, float]:
    """Pull the counters this report needs out of a /metrics dump."""
    text = path.read_text()
    out: dict[str, float] = {}
    for line in text.splitlines():
        if line.startswith("#") or not line.strip():
            continue
        m = re.match(r"^(\w+)(?:\{(.*)\})?\s+(\S+)$", line)
        if not m:
            continue
        name, labels, value = m.group(1), m.group(2) or "", m.group(3)
        try:
            val = float(value)
        except ValueError:
            continue
        if name == "lcp_cache_events_total":
            event = re.search(r'event="([^"]+)"', labels)
            if event:
                out[f"cache_{event.group(1)}"] = val
        elif name == "lcp_cache_usd_cost_avoided_total":
            out["usd_avoided"] = val
        elif name == "lcp_routed_total":
            out["routed"] = out.get("routed", 0.0) + val
    return out


def main(root: Path) -> int:
    rows = []
    for metrics_file in sorted(root.glob("u*.metrics.txt")):
        stem = metrics_file.name.split(".")[0]  # u64-sftrue
        m = re.match(r"u(\d+)(?:-sf(\w+))?$", stem)
        if not m:
            continue
        unique = int(m.group(1))
        single_flight = (m.group(2) or "true") == "true"
        c = scrape(metrics_file)
        hits = c.get("cache_hit", 0.0)
        misses = c.get("cache_miss", 0.0)
        total = hits + misses
        rows.append(
            {
                "unique": unique,
                "sf": single_flight,
                "coalesced": int(c.get("cache_coalesced", 0.0)),
                "expired": int(c.get("cache_wait_expired", 0.0)),
                "abandoned": int(c.get("cache_leader_abandoned", 0.0)),
                "requests": int(total),
                "hits": int(hits),
                "misses": int(misses),
                "hit_rate": (hits / total * 100.0) if total else 0.0,
                "upstream": int(c.get("routed", 0.0)),
                "usd_avoided": c.get("usd_avoided", 0.0),
            }
        )

    if not rows:
        print("no metrics scrapes found in", root)
        return 1

    rows.sort(key=lambda r: (r["unique"], r["sf"]))

    print("### Cache hit rate vs workload repeat rate\n")
    print(
        "| distinct prompts | single-flight | requests | hits | misses | coalesced "
        "| **upstream calls** | waits expired | modelled USD avoided |"
    )
    print("|---|---|---|---|---|---|---|---|---|")
    for r in rows:
        print(
            f"| {r['unique']} | {'on' if r['sf'] else 'off'} | {r['requests']} "
            f"| {r['hits']} | {r['misses']} | {r['coalesced']} "
            f"| **{r['upstream']}** | {r['expired']} | ${r['usd_avoided']:.6f} |"
        )
    print()
    print("Hit rate is a property of the traffic, not of the cache. The column that")
    print("says something about the cache is 'upstream calls' -- requests that did")
    print("not reach a backend at all.")
    print()
    print("A follower's first GET still counts a miss before it waits, so the miss")
    print("column does not fall when single-flight is on. That is deliberate: the")
    print("definition of a miss has not moved, and the fix is reported against")
    print("upstream calls, which is what it actually changes.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(Path(sys.argv[1] if len(sys.argv) > 1 else "loadtest/results/cache")))
