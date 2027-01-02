"""What the two shed arms did, read from the gateway rather than from locust.

Everything here comes from the gateway's own Prometheus scrape and its decision
log. Locust's view is deliberately not used for anything except latency: it can
see the ``x-lcp-shed`` header, but a client tally of a server decision is a
report, and this project has already published three arms whose in-process
counters said everything was fine while the thing being counted never ran.

The sanity checks are the point of this file as much as the tables are. An arm
that armed shedding and never shed produces exactly the same shaped output as
one that shed constantly -- 200s, latency, spend -- so the failure has to be
asserted rather than eyeballed.
"""

from __future__ import annotations

import csv
import re
import sys
from pathlib import Path

ARMS = ["off", "on"]


def scrape(path: Path) -> dict[str, float]:
    """Pull the counters this campaign cares about out of a metrics dump."""
    out: dict[str, float] = {}
    for line in path.read_text().splitlines():
        if line.startswith("#") or not line.strip():
            continue
        match = re.match(r"^(\w+)(?:\{(.*)\})?\s+(\S+)$", line)
        if not match:
            continue
        name, labels, raw = match.group(1), match.group(2) or "", match.group(3)
        try:
            value = float(raw)
        except ValueError:
            continue
        if name == "lcp_shed_events_total":
            reason = re.search(r'reason="([^"]+)"', labels)
            out[f"shed_{reason.group(1) if reason else 'unknown'}"] = value
            out["shed_total"] = out.get("shed_total", 0.0) + value
        elif name == "lcp_routed_total":
            backend = re.search(r'backend="([^"]+)"', labels)
            if backend:
                # Keyed by the configured backend *name*, which is not the tier
                # word: this campaign runs `mid,expensive`, so the cheaper of the
                # two is called "mid". An earlier version of the check below
                # looked for a hardcoded "cheap" and reported a working arm as
                # impossible.
                out[f"routed_{backend.group(1)}"] = value
        elif name == "lcp_modelled_usd_total":
            out["spend_usd"] = out.get("spend_usd", 0.0) + value
        elif name == "lcp_shedding_backends":
            backend = re.search(r'backend="([^"]+)"', labels)
            if backend:
                out[f"latched_{backend.group(1)}"] = value
        elif name == "lcp_decision_log_write_failures_total":
            out["dropped_rows"] = value
    return out


def locust_row(root: Path, arm: str, kind: str = "total") -> dict[str, float]:
    """Latency for the arm, from the named locust row.

    **Never the "Aggregated" row**, which the other summarisers in this directory
    also skip. Each request fires two events here, ``total`` and ``ttft``, so
    Aggregated doubles the request count and — worse — reports percentiles over
    the two distributions mixed together. On this campaign's off arm that read as
    p50 2000 ms, when total was 2200 and TTFT was 1800: a number that describes
    neither thing being measured.
    """
    path = root / f"{arm}_stats.csv"
    if not path.exists():
        return {}
    with path.open() as handle:
        for row in csv.DictReader(handle):
            if row.get("Name", "").endswith(kind):
                return {
                    "requests": float(row["Request Count"]),
                    "failures": float(row["Failure Count"]),
                    "p50": float(row["50%"]),
                    "p95": float(row["95%"]),
                    "p99": float(row["99%"]),
                }
    return {}


def answered_by(root: Path, arm: str) -> dict[str, dict[str, float]]:
    """Requests and latency per model, as named in the responses themselves."""
    path = root / f"{arm}_stats.csv"
    if not path.exists():
        return {}
    with path.open() as handle:
        return {
            row["Name"].split(" answered-by ")[1]: {
                "requests": float(row["Request Count"]),
                "mean": float(row["Average Response Time"]),
                "p50": float(row["50%"]),
                "p95": float(row["95%"]),
            }
            for row in csv.DictReader(handle)
            if " answered-by " in row.get("Name", "")
        }


def check(arms: dict[str, dict]) -> list[str]:
    """Every way this campaign can be wrong while looking right."""
    problems: list[str] = []

    off, on = arms.get("off", {}), arms.get("on", {})
    if not off or not on:
        return ["one of the two arms produced no metrics at all"]

    if off.get("shed_total", 0.0) != 0.0:
        problems.append(
            f"the OFF arm shed {off['shed_total']:.0f} requests. It is the "
            "control; if it sheds there is nothing to compare against."
        )
    if on.get("shed_total", 0.0) == 0.0:
        problems.append(
            "the ON arm shed nothing. It armed (the runner checked the log) but "
            "the backend never crossed the high watermark, so this arm measured "
            "an ordinary run and the tables below mean nothing. Lower SHED_HIGH "
            "or raise SHED_USERS."
        )
    for arm, counters in arms.items():
        if counters.get("failures", 0.0) > 0:
            problems.append(
                f"the {arm.upper()} arm had {counters['failures']:.0f} failed "
                "requests; latency percentiles over a failing arm are not "
                "comparable to a clean one"
            )
        if not counters.get("requests"):
            problems.append(f"the {arm.upper()} arm recorded no requests")
    # Name-independent: whatever the shed target backend is called, the ON arm
    # must have sent traffic somewhere the OFF arm did not.
    on_backends = {k for k, v in on.items() if k.startswith("routed_") and v > 0}
    off_backends = {k for k, v in off.items() if k.startswith("routed_") and v > 0}
    if on.get("shed_total", 0.0) > 0 and not (on_backends - off_backends):
        problems.append(
            f"the ON arm counted {on['shed_total']:.0f} sheds but routed to the "
            f"same backends as the control ({sorted(on_backends)}), which cannot "
            "both be true"
        )
    if on.get("shed_total", 0.0) > 0 and not (set(on["answered_by"]) - set(off["answered_by"])):
        problems.append(
            f"the ON arm counted {on['shed_total']:.0f} sheds but no response named a "
            f"model the control did not use ({sorted(on['answered_by'])}): the cheaper "
            "model never answered"
        )
    return problems


def main(root: Path) -> int:
    arms: dict[str, dict] = {}
    for arm in ARMS:
        path = root / f"{arm}.metrics.txt"
        if not path.exists():
            continue
        arms[arm] = {
            **scrape(path),
            **locust_row(root, arm),
            "answered_by": answered_by(root, arm),
        }

    if not arms:
        print("no metrics scrapes found in", root)
        return 1

    print("## Latency, client-observed\n")
    print("| arm | requests | failures | p50 ms | p95 ms | p99 ms |")
    print("|---|---|---|---|---|---|")
    for arm in ARMS:
        row = arms.get(arm)
        if not row:
            continue
        print(
            f"| {arm} | {row.get('requests', 0):.0f} | {row.get('failures', 0):.0f} "
            f"| {row.get('p50', 0):.0f} | {row.get('p95', 0):.0f} "
            f"| {row.get('p99', 0):.0f} |"
        )

    print("\n## Which model answered, from the responses\n")
    print("| arm | model | requests | mean ms | p50 ms | p95 ms |")
    print("|---|---|---|---|---|---|")
    for arm in ARMS:
        for model, row in sorted(arms.get(arm, {}).get("answered_by", {}).items()):
            print(
                f"| {arm} | `{model}` | {row['requests']:.0f} | {row['mean']:.0f} "
                f"| {row['p50']:.0f} | {row['p95']:.0f} |"
            )

    backends = sorted(
        {k.removeprefix("routed_") for row in arms.values() for k in row if k.startswith("routed_")}
    )
    print("\n## Where the requests went, from the gateway's own counters\n")
    print("| arm | " + " | ".join(f"-> {b}" for b in backends) + " | shed | modelled spend |")
    print("|---" * (len(backends) + 3) + "|")
    for arm in ARMS:
        row = arms.get(arm)
        if not row:
            continue
        cells = " | ".join(f"{row.get('routed_' + b, 0):.0f}" for b in backends)
        print(
            f"| {arm} | {cells} | {row.get('shed_total', 0):.0f} | ${row.get('spend_usd', 0):.6f} |"
        )

    # Per request: a faster arm serves more of them in the same time, so the
    # totals above are not comparable.
    off_each, on_each = (
        arms.get(a, {}).get("spend_usd", 0.0)
        / max(1.0, sum(v for k, v in arms.get(a, {}).items() if k.startswith("routed_")))
        for a in ARMS
    )
    if off_each:
        print(
            f"\nmodelled spend per request: ${off_each:.8f} off, ${on_each:.8f} on "
            f"({(on_each - off_each) / off_each * 100:+.1f}%)"
        )

    reasons = {
        k: v for k, v in arms.get("on", {}).items() if k.startswith("shed_") and k != "shed_total"
    }
    if reasons:
        print("\n## Why the ON arm shed\n")
        for name, value in sorted(reasons.items()):
            print(f"  {name.removeprefix('shed_')}: {value:.0f}")

    dropped = max(row.get("dropped_rows", 0.0) for row in arms.values())
    if dropped:
        print(
            f"\n!! {dropped:.0f} decision-log rows were dropped across these arms. "
            "Any per-request table built from the log is a floor, not a total."
        )

    problems = check(arms)
    if problems:
        print("\n## This campaign is not publishable\n")
        for problem in problems:
            print(f"  !! {problem}")
        return 1

    print(
        "\nsanity checks passed: the off arm shed nothing, the on arm shed, "
        "and neither arm had failures."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(Path(sys.argv[1] if len(sys.argv) > 1 else "loadtest/results/shed")))
