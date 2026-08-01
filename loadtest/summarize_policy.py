"""What the policy stage costs, against the number of rules it walks.

One number from one policy file would say nothing transferable. Evaluation is
linear in rules x served models, so the shape is the result and a sweep is the
only honest way to report it.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ARMS = ["none", "1", "10", "100", "1000"]


def scrape(path: Path) -> dict[str, float]:
    out: dict[str, float] = {}
    for line in path.read_text().splitlines():
        if line.startswith("#") or not line.strip():
            continue
        m = re.match(r"^(\w+)(?:\{(.*)\})?\s+(\S+)$", line)
        if not m:
            continue
        name, labels, raw = m.group(1), m.group(2) or "", m.group(3)
        try:
            value = float(raw)
        except ValueError:
            continue
        if name in ("lcp_stage_duration_seconds_sum", "lcp_stage_duration_seconds_count"):
            stage = re.search(r'stage="([^"]+)"', labels)
            if stage:
                out[f"{name[-3:]}_{stage.group(1)}"] = value
        elif name == "lcp_policy_denials_total":
            out["denials"] = out.get("denials", 0.0) + value
    return out


def main(root: Path) -> int:
    rows = []
    for arm in ARMS:
        path = root / f"{arm}.metrics.txt"
        if not path.exists():
            continue
        c = scrape(path)
        count = c.get("unt_policy", 0.0)
        rows.append(
            {
                "arm": arm,
                "requests": int(count),
                "policy_ms": (c.get("sum_policy", 0.0) / count * 1000.0) if count else 0.0,
                "auth_ms": (
                    c.get("sum_auth", 0.0) / c["unt_auth"] * 1000.0 if c.get("unt_auth") else 0.0
                ),
                "denials": int(c.get("denials", 0.0)),
            }
        )

    if not rows:
        print("no metrics scrapes found in", root)
        return 1

    print("### What the policy stage costs\n")
    print("| rules | requests | policy stage (mean) | auth, for scale | denials |")
    print("|---|---|---|---|---|")
    for r in rows:
        label = "none (allow-list)" if r["arm"] == "none" else r["arm"]
        print(
            f"| {label} | {r['requests']} | **{r['policy_ms']:.4f} ms** "
            f"| {r['auth_ms']:.4f} ms | {r['denials']} |"
        )

    baseline = next((r for r in rows if r["arm"] == "none"), None)
    if baseline and baseline["policy_ms"]:
        print()
        for r in rows:
            if r["arm"] == "none":
                continue
            factor = r["policy_ms"] / baseline["policy_ms"]
            print(f"- {r['arm']} rules: {factor:.1f}x the allow-list check")

    print()
    print("Measured with the cache on and 8 distinct prompts, so most requests are")
    print("hits: the policy stage runs on every request either way, and serving")
    print("from cache keeps the GPU's variance out of a microsecond-scale number.")
    print()
    print("Every arm must show zero denials. A denied request skips the stages")
    print("after policy, so an arm that was quietly refusing traffic would be")
    print("timing a shorter path and reporting it as the same one.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(Path(sys.argv[1] if len(sys.argv) > 1 else "loadtest/results/policy")))
