"""Measure what shedding to a cheaper model costs in answer quality.

The plan for this repo says it in one line: *only ship shedding if you first
measure the answer-quality delta on a held-out set.* This is that measurement,
and the gateway will not arm shedding without the file it writes.

**No LLM judge.** Every task here is graded by a function. A judge would make the
headline number depend on a third model whose own delta nobody measured, and
"the cheap model lost 4 points" would then mean "a third model believed it lost 4
points". Machine grading buys that back at the cost of only being able to ask
questions with one right answer, which is a real and stated limitation.

**Paired, not two independent runs.** Both models see the same task, so the
statistic is the count of tasks where they *disagree*: ``b`` where the expensive
model was right and the cheap one wrong, ``c`` where it went the other way. The
delta is ``(b - c) / n`` and its uncertainty comes from ``b + c`` alone. Two
independent accuracies would throw that pairing away and widen the interval for
nothing.

**The interval is the output, not the point estimate.** A small set produces a
wide interval, and the gate compares the interval's *upper bound* against the
tolerance. That is deliberate: gating on the point estimate would let a 60-task
run arm shedding on a "3 point" delta whose honest range reached 15. Measure
more if the gate refuses; do not lower the bar.

    .venv/bin/python -m evals.shed_quality
    .venv/bin/python -m evals.shed_quality --expensive llama3.2:1b --cheap qwen3.5:0.8b --write

Needs Ollama on 11434 with both models pulled. Nothing here starts a gateway or
touches Redis or Postgres.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import math
import re
import statistics
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx

HERE = Path(__file__).parent
TASKS_FILE = HERE / "shed_tasks.json"
RESULTS_DIR = HERE / "results" / "shed-quality"
# Where the gateway looks. One well-known path rather than a configurable one:
# the point is that the report and the code that gates on it cannot disagree
# about where it lives.
REPORT_FILE = HERE / "results" / "shed_quality.json"

# Greedy decoding. The measurement has to be reproducible from the committed
# task file, and a sampled run is not -- two runs of the same model would differ
# by more than the delta being measured. The cost is that this is temperature-0
# accuracy, which is not the accuracy production traffic sees.
TEMPERATURE = 0.0
MAX_TOKENS = 96


# -- grading -----------------------------------------------------------------


def normalise(text: str) -> list[str]:
    """Lowercase, punctuation to spaces, split, then trim each token.

    Word tokens rather than a substring test, because substring matching is how
    an eval quietly scores "120" as a correct answer to a question whose answer
    was "12".

    ``.`` and ``:`` survive *inside* a token so that ``0.4`` and ``15:35`` stay
    whole, and are trimmed from the ends so that ``42.`` is still ``42``. Getting
    only the first half of that right marks every correctly-answered task whose
    model ended its sentence as wrong -- which is most of them, and which reads
    as the model being bad rather than the grader being.
    """
    raw = re.sub(r"[^a-z0-9.:_]+", " ", text.lower()).split()
    return [trimmed for token in raw if (trimmed := token.strip(".:"))]


def _phrase_in(tokens: list[str], phrase: str) -> bool:
    wanted = normalise(phrase)
    if not wanted:
        return False
    return any(
        tokens[i:i + len(wanted)] == wanted
        for i in range(len(tokens) - len(wanted) + 1)
    )


def strip_fence(text: str) -> str:
    """Remove a ```json fence if the model added one despite being told not to.

    Being lenient here is deliberate. The fence is a formatting slip and the
    JSON *content* is what this task is asking about; conflating the two would
    score one failure twice. fmt-* items that test shape alone use `one_word`.
    """
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    return (fenced.group(1) if fenced else text).strip()


def _json_matches(actual, expected) -> bool:
    """Expected values compare case-insensitively; extra keys are tolerated.

    Extra keys pass because the task asked for a value and got it. A missing or
    wrong value fails. Lists compare in order.
    """
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return False
        lowered = {str(k).lower(): v for k, v in actual.items()}
        return all(_json_matches(lowered.get(k.lower()), v) for k, v in expected.items())
    if isinstance(expected, list):
        return (
            isinstance(actual, list)
            and len(actual) == len(expected)
            and all(_json_matches(a, e) for a, e in zip(actual, expected, strict=True))
        )
    if isinstance(expected, bool) or isinstance(actual, bool):
        # Before the numeric branch: in Python True == 1, and a model answering
        # 1 to a boolean question has not answered the question.
        return actual is expected
    if isinstance(expected, int | float):
        return isinstance(actual, int | float) and float(actual) == float(expected)
    return isinstance(actual, str) and actual.strip().lower() == str(expected).lower()


def grade(task: dict, output: str) -> bool:
    """True if this output answers this task. Never raises; a crash is a fail."""
    if not output.strip():
        return False
    kind = task["grader"]
    try:
        if kind == "contains":
            tokens = normalise(output)
            return any(_phrase_in(tokens, e) for e in task["expect"])
        if kind == "label":
            tokens = normalise(output)
            hit = any(_phrase_in(tokens, e) for e in task["expect"])
            # A model that names both labels has not classified anything, and
            # scoring it correct for having mentioned the right one in passing
            # is how a classification eval reports accuracy it did not earn.
            missed = any(_phrase_in(tokens, r) for r in task.get("reject", []))
            return hit and not missed
        if kind == "one_word":
            tokens = normalise(output)
            return len(tokens) == 1 and tokens[0] in {e.lower() for e in task["expect"]}
        if kind == "json":
            return _json_matches(json.loads(strip_fence(output)), task["expect_json"])
    except (json.JSONDecodeError, ValueError, TypeError, KeyError):
        return False
    raise SystemExit(f"unknown grader {kind!r} on task {task['id']!r}")


# -- running -----------------------------------------------------------------


@dataclass
class Answer:
    task_id: str
    category: str
    output: str
    correct: bool
    latency_s: float


@dataclass
class ModelRun:
    model: str
    answers: list[Answer] = field(default_factory=list)

    @property
    def correct(self) -> int:
        return sum(1 for a in self.answers if a.correct)

    @property
    def accuracy(self) -> float:
        return self.correct / len(self.answers) if self.answers else 0.0

    def by_category(self) -> dict[str, tuple[int, int]]:
        out: dict[str, list[int]] = {}
        for a in self.answers:
            bucket = out.setdefault(a.category, [0, 0])
            bucket[0] += int(a.correct)
            bucket[1] += 1
        return {k: (v[0], v[1]) for k, v in out.items()}


async def ask(client: httpx.AsyncClient, model: str, task: dict) -> Answer:
    started = time.perf_counter()
    response = await client.post("/v1/chat/completions", json={
        "model": model,
        "messages": [{"role": "user", "content": task["prompt"]}],
        "temperature": TEMPERATURE,
        "max_tokens": MAX_TOKENS,
        "stream": False,
    })
    response.raise_for_status()
    body = response.json()
    output = (body["choices"][0]["message"].get("content") or "")
    return Answer(
        task_id=task["id"], category=task["category"], output=output,
        correct=grade(task, output), latency_s=time.perf_counter() - started,
    )


async def run_model(base_url: str, model: str, tasks: list[dict], timeout: float) -> ModelRun:
    """One task at a time.

    Sequential because this host has one GPU: concurrent requests would measure
    queueing, and more importantly Ollama serialises them anyway, so the only
    thing concurrency would add is the chance of an eviction mid-run.
    """
    run = ModelRun(model=model)
    async with httpx.AsyncClient(base_url=base_url, timeout=timeout) as client:
        # Warm: the first call pays the load, which on this host is tens of
        # seconds and belongs to nothing being measured here.
        await client.post("/v1/chat/completions", json={
            "model": model, "messages": [{"role": "user", "content": "hello"}],
            "max_tokens": 1, "stream": False,
        })
        for index, task in enumerate(tasks, 1):
            run.answers.append(await ask(client, model, task))
            if index % 20 == 0:
                print(f"  {model}: {index}/{len(tasks)}")
    return run


# -- statistics --------------------------------------------------------------


@dataclass(frozen=True)
class Delta:
    """The paired difference in accuracy, expensive minus cheap."""

    n: int
    both_right: int
    both_wrong: int
    only_expensive: int  # b: shedding this task would have lost the answer
    only_cheap: int      # c: shedding this task would have gained one

    @property
    def point(self) -> float:
        return (self.only_expensive - self.only_cheap) / self.n if self.n else 0.0

    @property
    def stderr(self) -> float:
        """Standard error of the paired difference.

        Only the discordant pairs carry information: tasks both models got right
        (or both got wrong) tell you nothing about which is better, so they do
        not appear here. n still divides, because the delta is expressed per
        task attempted.
        """
        return math.sqrt(self.only_expensive + self.only_cheap) / self.n if self.n else 0.0

    @property
    def ci95(self) -> tuple[float, float]:
        half = 1.96 * self.stderr
        return self.point - half, self.point + half

    @property
    def upper(self) -> float:
        """The number the gate reads. See the module docstring."""
        return self.ci95[1]

    def mcnemar_p(self) -> float:
        """Exact two-sided binomial test on the discordant pairs.

        Under "the two models are equally good", each disagreement is a coin
        flip. Exact rather than chi-square because the discordant counts here are
        small enough that the approximation is the wrong tool.
        """
        b, c = self.only_expensive, self.only_cheap
        total = b + c
        if total == 0:
            return 1.0
        observed = min(b, c)
        tail = sum(math.comb(total, k) for k in range(observed + 1)) / (2 ** total)
        return min(1.0, 2 * tail)


def compare(expensive: ModelRun, cheap: ModelRun) -> Delta:
    paired = {a.task_id: a.correct for a in cheap.answers}
    counts = {"both_right": 0, "both_wrong": 0, "only_expensive": 0, "only_cheap": 0}
    for answer in expensive.answers:
        other = paired[answer.task_id]
        if answer.correct and other:
            counts["both_right"] += 1
        elif answer.correct:
            counts["only_expensive"] += 1
        elif other:
            counts["only_cheap"] += 1
        else:
            counts["both_wrong"] += 1
    return Delta(n=len(expensive.answers), **counts)


# -- report ------------------------------------------------------------------


def build_report(expensive: ModelRun, cheap: ModelRun, delta: Delta, tolerance: float) -> dict:
    categories = {}
    cheap_cats = cheap.by_category()
    for name, (right, total) in expensive.by_category().items():
        c_right, c_total = cheap_cats[name]
        categories[name] = {
            "n": total,
            "expensive_correct": right,
            "cheap_correct": c_right,
            "expensive_accuracy": round(right / total, 4),
            "cheap_accuracy": round(c_right / c_total, 4),
            "delta": round(right / total - c_right / c_total, 4),
        }
    low, high = delta.ci95
    return {
        "generated_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "task_file": TASKS_FILE.name,
        "expensive_model": expensive.model,
        "cheap_model": cheap.model,
        "n": delta.n,
        "temperature": TEMPERATURE,
        "expensive_accuracy": round(expensive.accuracy, 4),
        "cheap_accuracy": round(cheap.accuracy, 4),
        "delta": round(delta.point, 4),
        "delta_ci95_low": round(low, 4),
        "delta_ci95_high": round(high, 4),
        "discordant": {
            "only_expensive_correct": delta.only_expensive,
            "only_cheap_correct": delta.only_cheap,
            "both_correct": delta.both_right,
            "both_wrong": delta.both_wrong,
        },
        "mcnemar_p": round(delta.mcnemar_p(), 4),
        "tolerance_used_at_measurement": tolerance,
        "within_tolerance": delta.upper <= tolerance,
        "median_latency_s": {
            expensive.model: round(statistics.median(a.latency_s for a in expensive.answers), 3),
            cheap.model: round(statistics.median(a.latency_s for a in cheap.answers), 3),
        },
        "categories": categories,
        "caveat": (
            "One task family, machine-graded, greedy decoding. This is the shed "
            "delta on short deterministic-answer tasks and nothing else; it does "
            "not transfer to long-form, code or multi-turn workloads."
        ),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://localhost:11434")
    parser.add_argument("--expensive", default="llama3.2:1b",
                        help="the model traffic would normally reach")
    parser.add_argument("--cheap", default="qwen3.5:0.8b",
                        help="the model shedding would send it to instead")
    parser.add_argument("--tolerance", type=float, default=0.10,
                        help="accuracy the gate is willing to give up (default 0.10, "
                             "chosen before the first run rather than after seeing one)")
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument("--limit", type=int, default=None,
                        help="run only the first N tasks (for a smoke check; a report "
                             "written from a truncated run is marked as such)")
    parser.add_argument("--write", action="store_true",
                        help=f"write {REPORT_FILE.relative_to(HERE.parent)}, which is "
                             "what LCP_SHED_ENABLED reads before arming")
    args = parser.parse_args()

    tasks = json.loads(TASKS_FILE.read_text())["tasks"]
    if args.limit:
        tasks = tasks[:args.limit]
    print(f"{len(tasks)} tasks · expensive={args.expensive} · cheap={args.cheap}")

    expensive = asyncio.run(run_model(args.base_url, args.expensive, tasks, args.timeout))
    cheap = asyncio.run(run_model(args.base_url, args.cheap, tasks, args.timeout))
    delta = compare(expensive, cheap)
    report = build_report(expensive, cheap, delta, args.tolerance)
    if args.limit:
        report["truncated_to"] = args.limit

    print("\n## Accuracy\n")
    print("| model | correct | n | accuracy |")
    print("|---|---|---|---|")
    for run in (expensive, cheap):
        print(f"| {run.model} | {run.correct} | {len(run.answers)} | {run.accuracy:.3f} |")

    print("\n## By category\n")
    print("| category | n | expensive | cheap | delta |")
    print("|---|---|---|---|---|")
    for name, row in sorted(report["categories"].items()):
        print(f"| {name} | {row['n']} | {row['expensive_accuracy']:.3f} "
              f"| {row['cheap_accuracy']:.3f} | {row['delta']:+.3f} |")

    low, high = delta.ci95
    print(f"\ndelta (expensive - cheap) = {delta.point:+.4f}  "
          f"95% CI [{low:+.4f}, {high:+.4f}]  McNemar p = {delta.mcnemar_p():.4f}")
    print(f"discordant pairs: expensive-only {delta.only_expensive}, "
          f"cheap-only {delta.only_cheap} "
          f"(both right {delta.both_right}, both wrong {delta.both_wrong})")
    verdict = ("WITHIN — shedding may arm" if report["within_tolerance"]
               else "OVER — shedding will not arm")
    print(f"\ngate: upper bound {high:+.4f} vs tolerance {args.tolerance:+.4f} -> {verdict}")

    # The tasks where shedding would have cost the answer. The single most useful
    # output here: "how much do you lose" is a number, but "what do you lose" is
    # what tells you whether your workload looks like this set.
    lost = [a for a in expensive.answers
            if a.correct and not next(x.correct for x in cheap.answers if x.task_id == a.task_id)]
    if lost:
        print(f"\n## Tasks shedding would have got wrong ({len(lost)})\n")
        for answer in lost[:15]:
            cheap_out = next(x for x in cheap.answers if x.task_id == answer.task_id).output
            print(f"  {answer.task_id} [{answer.category}] cheap said: "
                  f"{cheap_out.strip()[:90]!r}")

    if args.write:
        RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
        raw = {
            "report": report,
            "answers": {
                run.model: [
                    {"task_id": a.task_id, "category": a.category,
                     "correct": a.correct, "output": a.output}
                    for a in run.answers
                ]
                for run in (expensive, cheap)
            },
        }
        archive = RESULTS_DIR / f"{stamp}.json"
        archive.write_text(json.dumps(raw, indent=2) + "\n")
        REPORT_FILE.write_text(json.dumps(report, indent=2) + "\n")
        print(f"\nwrote {archive}")
        print(f"wrote {REPORT_FILE}  <- the gateway reads this")


if __name__ == "__main__":
    main()
