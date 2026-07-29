"""Turn committed locust CSVs into the markdown tables used in the README.

The README numbers are generated from the raw run artefacts rather than typed by
hand, so there is no gap between what was measured and what is claimed:

    .venv/bin/python loadtest/summarize.py loadtest/results/direct

Pass two result directories to also emit the proxy-overhead delta:

    .venv/bin/python loadtest/summarize.py loadtest/results/direct loadtest/results/gateway
"""

from __future__ import annotations

import csv
import sys
from pathlib import Path

LEVELS = (1, 10, 50)


def read_stats(prefix: Path) -> dict[str, dict[str, str]]:
    """Return {row name: row} for one locust ``_stats.csv``."""
    path = prefix.with_name(prefix.name + "_stats.csv")
    if not path.exists():
        return {}
    with path.open() as handle:
        return {row["Name"]: row for row in csv.DictReader(handle) if row["Name"] != "Aggregated"}


def _num(row: dict[str, str], key: str) -> float:
    return float(row[key])


def latency_table(results_dir: Path, kind: str) -> list[str]:
    """kind is the locust row suffix: 'total' or 'ttft'."""
    lines = [
        "| concurrent users | requests | failures | p50 (ms) | p95 (ms) | p99 (ms) "
        "| throughput (req/s) |",
        "|---|---|---|---|---|---|---|",
    ]
    for users in LEVELS:
        rows = read_stats(results_dir / f"c{users}")
        row = next((r for name, r in rows.items() if name.endswith(kind)), None)
        if row is None:
            lines.append(f"| {users} | _no data_ | | | | | |")
            continue
        lines.append(
            f"| {users} | {int(_num(row, 'Request Count'))} "
            f"| {int(_num(row, 'Failure Count'))} "
            f"| {_num(row, '50%'):.0f} | {_num(row, '95%'):.0f} | {_num(row, '99%'):.0f} "
            f"| {_num(row, 'Requests/s'):.2f} |"
        )
    return lines


def overhead_table(direct: Path, gateway: Path) -> list[str]:
    lines = [
        "| concurrent users | metric | direct (ms) | via gateway (ms) | added (ms) | added (%) |",
        "|---|---|---|---|---|---|",
    ]
    for users in LEVELS:
        d_rows = read_stats(direct / f"c{users}")
        g_rows = read_stats(gateway / f"c{users}")
        for kind in ("ttft", "total"):
            d = next((r for n, r in d_rows.items() if n.endswith(kind)), None)
            g = next((r for n, r in g_rows.items() if n.endswith(kind)), None)
            if d is None or g is None:
                continue
            for pct in ("50%", "95%", "99%"):
                dv, gv = _num(d, pct), _num(g, pct)
                pct_label = "p" + pct.rstrip("%")
                delta = gv - dv
                rel = (delta / dv * 100.0) if dv else float("nan")
                lines.append(
                    f"| {users} | {kind} {pct_label} | {dv:.0f} | {gv:.0f} "
                    f"| {delta:+.0f} | {rel:+.1f}% |"
                )
    return lines


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    direct = Path(argv[0])
    print(f"### Total latency — {direct.name}\n")
    print("\n".join(latency_table(direct, "total")))
    print(f"\n### Time to first token — {direct.name}\n")
    print("\n".join(latency_table(direct, "ttft")))
    if len(argv) > 1:
        gateway = Path(argv[1])
        print(f"\n### Total latency — {gateway.name}\n")
        print("\n".join(latency_table(gateway, "total")))
        print(f"\n### Time to first token — {gateway.name}\n")
        print("\n".join(latency_table(gateway, "ttft")))
        print("\n### Proxy overhead\n")
        print("\n".join(overhead_table(direct, gateway)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
