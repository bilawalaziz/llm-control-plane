"""Turn the semantic-cache campaign's scrapes into the two tables that matter.

The first is what the layer bought: how many requests stopped reaching a
backend, against the control arm with the layer off.

The second is what it cost, and it is the one worth leading with. The semantic
stage runs on **every exact miss**, hit or not, so its cost is paid by the
requests it fails to help as well as the ones it does. Reading hit rate without
it would make an expensive feature look free.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ARMS = ["off", "0.90", "0.93", "0.95"]


def scrape(path: Path) -> dict[str, float]:
    out: dict[str, float] = {}
    for line in path.read_text().splitlines():
        if line.startswith("#") or not line.strip():
            continue
        m = re.match(r'^(\w+)(?:\{(.*)\})?\s+(\S+)$', line)
        if not m:
            continue
        name, labels, raw = m.group(1), m.group(2) or "", m.group(3)
        try:
            value = float(raw)
        except ValueError:
            continue

        if name == "lcp_cache_events_total":
            event = re.search(r'event="([^"]+)"', labels)
            if event:
                out[f"cache_{event.group(1)}"] = value
        elif name == "lcp_semantic_cache_events_total":
            event = re.search(r'event="([^"]+)"', labels)
            if event:
                out[f"sem_{event.group(1)}"] = value
        elif name == "lcp_cache_usd_cost_avoided_total":
            out["usd_avoided"] = value
        elif name == "lcp_routed_total":
            out["routed"] = out.get("routed", 0.0) + value
        elif name == "lcp_stage_duration_seconds_sum":
            stage = re.search(r'stage="([^"]+)"', labels)
            if stage:
                out[f"stage_sum_{stage.group(1)}"] = value
        elif name == "lcp_stage_duration_seconds_count":
            stage = re.search(r'stage="([^"]+)"', labels)
            if stage:
                out[f"stage_count_{stage.group(1)}"] = value
        elif name == "lcp_embedding_duration_seconds_sum":
            out["embed_sum"] = value
        elif name == "lcp_embedding_duration_seconds_count":
            out["embed_count"] = value
        elif name == "lcp_decision_log_write_failures_total":
            out["log_dropped"] = value
    return out


def mean_ms(counters: dict[str, float], stage: str) -> float:
    count = counters.get(f"stage_count_{stage}", 0.0)
    if not count:
        return 0.0
    return counters[f"stage_sum_{stage}"] / count * 1000.0


def main(root: Path) -> int:
    arms: dict[str, dict[str, float]] = {}
    for arm in ARMS:
        path = root / f"{arm}.metrics.txt"
        if path.exists():
            arms[arm] = scrape(path)
    if not arms:
        print("no metrics scrapes found in", root)
        return 1

    print("### What the semantic layer removed from the backend\n")
    print("| threshold | requests | exact hits | semantic hits | misses "
          "| **upstream calls** | modelled USD avoided |")
    print("|---|---|---|---|---|---|---|")
    for arm, c in arms.items():
        exact = c.get("cache_hit", 0.0)
        semantic = c.get("sem_hit", 0.0)
        misses = c.get("cache_miss", 0.0)
        total = exact + misses
        label = "off (control)" if arm == "off" else arm
        print(
            f"| {label} | {int(total)} | {int(exact)} | {int(semantic)} "
            f"| {int(misses - semantic)} | **{int(c.get('routed', 0.0))}** "
            f"| ${c.get('usd_avoided', 0.0):.6f} |"
        )

    print()
    print("A semantic hit is counted inside the exact-cache miss population: it")
    print("only runs *because* the exact lookup missed. The misses column here is")
    print("net of them, so the three hit columns and it sum to requests.")

    print("\n### What it cost, per request, in the gateway\n")
    print("| threshold | auth | ratelimit | policy | cache | **semantic** "
          "| of which embedding | admission | gateway total |")
    print("|---|---|---|---|---|---|---|---|---|")
    for arm, c in arms.items():
        stages = ["auth", "ratelimit", "policy", "cache", "semantic", "admission"]
        totals = {s: mean_ms(c, s) for s in stages}
        embed = (
            c.get("embed_sum", 0.0) / c["embed_count"] * 1000.0
            if c.get("embed_count") else 0.0
        )
        label = "off (control)" if arm == "off" else arm
        print(
            f"| {label} | {totals['auth']:.3f} | {totals['ratelimit']:.3f} "
            f"| {totals['policy']:.3f} | {totals['cache']:.3f} "
            f"| **{totals['semantic']:.3f}** | {embed:.3f} "
            f"| {totals['admission']:.3f} | {sum(totals.values()):.3f} |"
        )
    print()
    print("Milliseconds, mean, from lcp_stage_duration_seconds. The semantic")
    print("column is the mean over the requests that *ran* the stage -- every")
    print("exact miss -- not over all requests, so it is the cost of asking the")
    print("question rather than the cost of the answer.")

    print("\n### Sanity checks\n")
    for arm, c in arms.items():
        keys = read_keys(root / f"{arm}.keys.txt")
        dropped = int(c.get("log_dropped", 0.0))
        skipped = int(c.get("sem_skipped", 0.0))
        dangling = int(c.get("sem_dangling", 0.0))
        note = []
        if dropped:
            note.append(f"**{dropped} decision-log rows dropped**")
        if skipped:
            note.append(f"{skipped} lookups skipped (no embedding)")
        if dangling:
            note.append(f"{dangling} dangling index entries")
        if keys:
            note.append(
                f"redis held {keys.get('cache_keys', '?')} answers, "
                f"{keys.get('semantic_vectors', '?')} vectors"
            )

        # Three ways an arm runs clean and measures nothing, each of which has
        # happened here. The first two were caught only by reading Redis
        # directly, because the store counters are incremented after an await
        # that a cancelled streaming teardown never reaches.
        if arm != "off":
            if not c.get("sem_hit") and not c.get("sem_miss"):
                note.append("**the semantic stage never ran — this arm tested nothing**")
            elif not c.get("sem_hit"):
                note.append(
                    "**zero semantic hits — the index was empty or nothing cleared "
                    "the threshold, so this arm measured the cost and none of the "
                    "benefit**"
                )
            if keys and keys.get("semantic_vectors") in ("0", "", None):
                note.append("**no vectors were ever indexed**")
        print(f"- `{arm}`: {', '.join(note) if note else 'clean'}")
    return 0


def read_keys(path: Path) -> dict[str, str]:
    """Ground truth from Redis, counted from outside the gateway process."""
    if not path.exists():
        return {}
    out = {}
    for line in path.read_text().splitlines():
        if "=" in line:
            key, _, value = line.partition("=")
            out[key.strip()] = value.strip()
    return out


if __name__ == "__main__":
    raise SystemExit(
        main(Path(sys.argv[1] if len(sys.argv) > 1 else "loadtest/results/semantic"))
    )
