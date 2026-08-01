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
# The gateway's own default `max_output_tokens_cap`, on purpose: this measures
# what the gateway would actually return, under the ceiling it actually applies.
#
# The first run of this script used 96 and reported the cheap model at 0.000
# accuracy across all 115 tasks. It was not wrong at anything -- qwen3.5:0.8b is
# a reasoning model, it spent the whole budget in `reasoning`, and every response
# came back with an empty `content` and finish_reason "length". A budget too
# small for a model's preamble does not produce a bad answer, it produces no
# answer, and the table it produces looks like a finding.
MAX_TOKENS = 512

# Refuse to publish a run where a model mostly failed to speak. See
# `sanity_check`.
MAX_EMPTY_FRACTION = 0.10
MAX_TRUNCATED_FRACTION = 0.20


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
    return any(tokens[i : i + len(wanted)] == wanted for i in range(len(tokens) - len(wanted) + 1))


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
    # Billed tokens, not answer length. A reasoning model charges for its
    # preamble, and shedding to one moves spend rather than saving it -- which
    # is invisible unless this is recorded.
    completion_tokens: int = 0
    # "length" means the answer was cut off. A truncated answer graded wrong is
    # a budget finding wearing a quality finding's clothes.
    finish_reason: str = ""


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

    @property
    def empty(self) -> int:
        return sum(1 for a in self.answers if not a.output.strip())

    @property
    def truncated(self) -> int:
        return sum(1 for a in self.answers if a.finish_reason == "length")

    def median_tokens(self) -> float:
        return statistics.median(a.completion_tokens for a in self.answers)

    def median_latency(self) -> float:
        return statistics.median(a.latency_s for a in self.answers)

    def median_answer_usd(self) -> float:
        """Modelled cost of a typical answer from this model.

        Tokens alone are the wrong comparison and the gate used to make it. Two
        models can bill the same number of tokens at very different rates -- on
        this rate card llama3.2:1b and llama3.2:3b both answer a short question
        in three tokens while the larger one charges 64% more for each -- so a
        token count on its own says nothing about whether shedding saves money.

        Output only. The prompt is identical across both arms of a paired run, so
        the input side very nearly cancels, and output dominates chat spend
        anyway -- the router's own cost ordering weights it 0.75 for the same
        reason.
        """
        from llm_control_plane.cost import usd_cost

        return statistics.median(usd_cost(self.model, 0, a.completion_tokens) for a in self.answers)

    def by_category(self) -> dict[str, tuple[int, int]]:
        """(correct, total) per task family.

        The headline delta hides the shape of the loss. A model that matches on
        recall and collapses on instruction-following has the same average as one
        that gives up a little everywhere, and only the first makes shedding
        unsafe for a caller parsing structured replies.
        """
        counts: dict[str, list[int]] = {}
        for answer in self.answers:
            bucket = counts.setdefault(answer.category, [0, 0])
            bucket[0] += int(answer.correct)
            bucket[1] += 1
        return {name: (right, total) for name, (right, total) in counts.items()}


def sanity_check(run: ModelRun, max_tokens: int = MAX_TOKENS) -> None:
    """Refuse to report a run that did not actually happen.

    The first version of this script had no such check. It ran an arm whose every
    response was empty, graded all 115 as wrong, and printed a clean table with a
    0.000 in it and a 74-point delta -- a confident, precise, entirely false
    result that nothing in the output contradicted.

    An arm cannot detect its own misconfiguration from the inside; the only
    defence is a check on the shape of what came back, placed before anything is
    written down. So: mostly-empty or mostly-truncated stops the run, loudly,
    rather than being folded into an accuracy.
    """
    n = len(run.answers)
    if not n:
        raise SystemExit(f"{run.model}: no answers at all")
    if run.empty > MAX_EMPTY_FRACTION * n:
        raise SystemExit(
            f"{run.model}: {run.empty}/{n} responses were empty. This is not an "
            f"accuracy of {run.accuracy:.3f}, it is a broken run.\n"
            f"  {run.truncated}/{n} stopped on finish_reason='length'.\n"
            "  Most likely: a reasoning model whose preamble consumed the whole "
            f"--max-tokens budget ({max_tokens}) before it emitted any content. "
            "Raise it and run again; do not grade this."
        )
    if run.truncated > MAX_TRUNCATED_FRACTION * n:
        raise SystemExit(
            f"{run.model}: {run.truncated}/{n} answers were cut off at "
            f"{max_tokens} tokens. Whatever this measures, it is the budget and "
            "not the model."
        )


async def ask(client: httpx.AsyncClient, model: str, task: dict, max_tokens: int) -> Answer:
    started = time.perf_counter()
    response = await client.post(
        "/v1/chat/completions",
        json={
            "model": model,
            "messages": [{"role": "user", "content": task["prompt"]}],
            "temperature": TEMPERATURE,
            "max_tokens": max_tokens,
            "stream": False,
        },
    )
    response.raise_for_status()
    body = response.json()
    choice = body["choices"][0]
    # `content` only. A reasoning model's `reasoning` field is not an answer:
    # the caller does not receive it, and grading it would score the gateway for
    # text no client ever sees.
    output = choice["message"].get("content") or ""
    return Answer(
        task_id=task["id"],
        category=task["category"],
        output=output,
        correct=grade(task, output),
        latency_s=time.perf_counter() - started,
        completion_tokens=(body.get("usage") or {}).get("completion_tokens", 0),
        finish_reason=choice.get("finish_reason") or "",
    )


async def run_model(
    base_url: str,
    model: str,
    tasks: list[dict],
    timeout: float,
    max_tokens: int = MAX_TOKENS,
) -> ModelRun:
    """One task at a time.

    Sequential because this host has one GPU: concurrent requests would measure
    queueing, and more importantly Ollama serialises them anyway, so the only
    thing concurrency would add is the chance of an eviction mid-run.
    """
    run = ModelRun(model=model)
    async with httpx.AsyncClient(base_url=base_url, timeout=timeout) as client:
        # Warm: the first call pays the load, which on this host is tens of
        # seconds and belongs to nothing being measured here.
        await client.post(
            "/v1/chat/completions",
            json={
                "model": model,
                "messages": [{"role": "user", "content": "hello"}],
                "max_tokens": 1,
                "stream": False,
            },
        )
        for index, task in enumerate(tasks, 1):
            run.answers.append(await ask(client, model, task, max_tokens))
            if index % 20 == 0:
                print(f"  {model}: {index}/{len(tasks)}")
    sanity_check(run, max_tokens)
    return run


# -- statistics --------------------------------------------------------------


@dataclass(frozen=True)
class Delta:
    """The paired difference in accuracy, expensive minus cheap."""

    n: int
    both_right: int
    both_wrong: int
    only_expensive: int  # b: shedding this task would have lost the answer
    only_cheap: int  # c: shedding this task would have gained one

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
        tail = sum(math.comb(total, k) for k in range(observed + 1)) / (2**total)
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
            expensive.model: round(expensive.median_latency(), 3),
            cheap.model: round(cheap.median_latency(), 3),
        },
        # What shedding to this model actually buys, as opposed to what the rate
        # card says it buys. A model that reasons before answering bills for the
        # reasoning, so "cheaper per 1k tokens" and "cheaper per answer" are
        # different claims and only the second one is the reason to shed.
        "median_completion_tokens": {
            expensive.model: expensive.median_tokens(),
            cheap.model: cheap.median_tokens(),
        },
        "cheaper_per_answer": cheap.median_answer_usd() < expensive.median_answer_usd(),
        "median_answer_usd": {
            expensive.model: round(expensive.median_answer_usd(), 10),
            cheap.model: round(cheap.median_answer_usd(), 10),
        },
        # Recorded, not gated on: at a few output tokens on an idle GPU this is
        # fixed overhead rather than generation speed, and shedding runs under
        # concurrency where a smaller model wins on throughput instead.
        "faster_per_answer": cheap.median_latency() < expensive.median_latency(),
        "latency_caveat": (
            "single-request, idle GPU, few-token answers: overhead-dominated and "
            "not evidence about behaviour under load"
        ),
        "truncated": {
            expensive.model: expensive.truncated,
            cheap.model: cheap.truncated,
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
    parser.add_argument(
        "--expensive", default="llama3.2:1b", help="the model traffic would normally reach"
    )
    parser.add_argument(
        "--cheap", default="qwen3.5:0.8b", help="the model shedding would send it to instead"
    )
    parser.add_argument(
        "--tolerance",
        type=float,
        default=0.10,
        help="accuracy the gate is willing to give up (default 0.10, "
        "chosen before the first run rather than after seeing one)",
    )
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument(
        "--max-tokens",
        type=int,
        default=MAX_TOKENS,
        help="output ceiling, defaulting to the gateway's own cap. "
        "Too small does not degrade a reasoning model's answer, "
        "it removes it — see MAX_TOKENS.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="run only the first N tasks (for a smoke check; a report "
        "written from a truncated run is marked as such)",
    )
    parser.add_argument(
        "--rebuild",
        default=None,
        metavar="ARCHIVE",
        help="recompute the report from a previous run's archive "
        "instead of calling any model. The archive stores "
        "every field the report derives from, so a change to "
        "the reporting does not cost another GPU run.",
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help=f"write {REPORT_FILE.relative_to(HERE.parent)}, which is "
        "what LCP_SHED_ENABLED reads before arming",
    )
    args = parser.parse_args()

    if args.rebuild:
        expensive, cheap = load_archive(Path(args.rebuild))
        print(
            f"rebuilt from {args.rebuild} · expensive={expensive.model} "
            f"· cheap={cheap.model} (no model was called)"
        )
    else:
        tasks = json.loads(TASKS_FILE.read_text())["tasks"]
        if args.limit:
            tasks = tasks[: args.limit]
        print(f"{len(tasks)} tasks · expensive={args.expensive} · cheap={args.cheap}")
        expensive, cheap = _measure(args, tasks)

    delta = compare(expensive, cheap)
    report = build_report(expensive, cheap, delta, args.tolerance)
    report["max_tokens"] = args.max_tokens
    if args.rebuild:
        report["rebuilt_from"] = Path(args.rebuild).name
    if args.limit:
        report["limited_to"] = args.limit
    _print_and_write(args, expensive, cheap, delta, report)


def load_archive(path: Path) -> tuple[ModelRun, ModelRun]:
    """Reconstruct both runs from an archive written by an earlier --write.

    Archives written before the archive carried token counts and latencies will
    rebuild with zeros in those fields rather than silently inventing them, so a
    rebuilt report says so where it cannot know.
    """
    raw = json.loads(path.read_text())
    order = [raw["report"]["expensive_model"], raw["report"]["cheap_model"]]
    runs = []
    for model in order:
        runs.append(
            ModelRun(
                model,
                [
                    Answer(
                        task_id=a["task_id"],
                        category=a["category"],
                        output=a["output"],
                        correct=a["correct"],
                        latency_s=a.get("latency_s", 0.0),
                        completion_tokens=a.get("completion_tokens", 0),
                        finish_reason=a.get("finish_reason", ""),
                    )
                    for a in raw["answers"][model]
                ],
            )
        )
    return runs[0], runs[1]


def _measure(args, tasks: list[dict]) -> tuple[ModelRun, ModelRun]:
    expensive = asyncio.run(
        run_model(args.base_url, args.expensive, tasks, args.timeout, args.max_tokens)
    )
    cheap = asyncio.run(run_model(args.base_url, args.cheap, tasks, args.timeout, args.max_tokens))
    return expensive, cheap


def _print_and_write(args, expensive, cheap, delta, report) -> None:
    print("\n## Accuracy\n")
    print("| model | correct | n | accuracy |")
    print("|---|---|---|---|")
    for run in (expensive, cheap):
        print(f"| {run.model} | {run.correct} | {len(run.answers)} | {run.accuracy:.3f} |")

    print("\n## By category\n")
    print("| category | n | expensive | cheap | delta |")
    print("|---|---|---|---|---|")
    for name, row in sorted(report["categories"].items()):
        print(
            f"| {name} | {row['n']} | {row['expensive_accuracy']:.3f} "
            f"| {row['cheap_accuracy']:.3f} | {row['delta']:+.3f} |"
        )

    low, high = delta.ci95
    print(
        f"\ndelta (expensive - cheap) = {delta.point:+.4f}  "
        f"95% CI [{low:+.4f}, {high:+.4f}]  McNemar p = {delta.mcnemar_p():.4f}"
    )
    print(
        f"discordant pairs: expensive-only {delta.only_expensive}, "
        f"cheap-only {delta.only_cheap} "
        f"(both right {delta.both_right}, both wrong {delta.both_wrong})"
    )
    verdict = (
        "WITHIN — shedding may arm"
        if report["within_tolerance"]
        else "OVER — shedding will not arm"
    )
    print(f"\ngate: upper bound {high:+.4f} vs tolerance {args.tolerance:+.4f} -> {verdict}")

    # Quality is the gate, but it is not the only way a shed target can be the
    # wrong one. A cheaper model that bills more tokens and takes longer per
    # answer relocates spend and adds latency, which is the opposite of both
    # reasons to shed -- and the rate card cannot see it.
    print("\n## What shedding to it would actually buy\n")
    print(
        "| model | median completion tokens | modelled cost per answer "
        "| median latency | truncated |"
    )
    print("|---|---|---|---|---|")
    for run in (expensive, cheap):
        print(
            f"| {run.model} | {run.median_tokens():.0f} "
            f"| ${run.median_answer_usd():.8f} | {run.median_latency():.2f} s "
            f"| {run.truncated} |"
        )
    if not report["cheaper_per_answer"]:
        print(
            f"\n  !! {cheap.model} does not cost less per answer than "
            f"{expensive.model}: ${cheap.median_answer_usd():.8f} vs "
            f"${expensive.median_answer_usd():.8f}. Shedding to it would "
            "relocate spend rather than reduce it, whatever the quality delta "
            "says, so the gate refuses it."
        )
    # Reported, deliberately not gated on. These answers are a few tokens long,
    # so their latency is almost entirely fixed overhead rather than generation,
    # and they are measured one at a time on an idle GPU -- which is the opposite
    # of the regime shedding runs in. A smaller model's advantage is throughput
    # under concurrency, and that belongs to the load campaign, not here.
    print(
        "\n  Latency above is single-request on an idle GPU at a few output "
        "tokens.\n  It measures overhead, not generation, and is not evidence "
        "either way\n  about behaviour under load. See loadtest/run_shed.sh."
    )

    # The tasks where shedding would have cost the answer. The single most useful
    # output here: "how much do you lose" is a number, but "what do you lose" is
    # what tells you whether your workload looks like this set.
    lost = [
        a
        for a in expensive.answers
        if a.correct and not next(x.correct for x in cheap.answers if x.task_id == a.task_id)
    ]
    if lost:
        print(f"\n## Tasks shedding would have got wrong ({len(lost)})\n")
        for answer in lost[:15]:
            cheap_out = next(x for x in cheap.answers if x.task_id == answer.task_id).output
            print(f"  {answer.task_id} [{answer.category}] cheap said: {cheap_out.strip()[:90]!r}")

    if args.write:
        RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
        raw = {
            "report": report,
            "answers": {
                run.model: [
                    {
                        "task_id": a.task_id,
                        "category": a.category,
                        "correct": a.correct,
                        "output": a.output,
                        "completion_tokens": a.completion_tokens,
                        "finish_reason": a.finish_reason,
                        "latency_s": round(a.latency_s, 4),
                    }
                    for a in run.answers
                ]
                for run in (expensive, cheap)
            },
        }
        # Every field the report is derived from, so a report can be rebuilt
        # after a reporting change without spending the GPU time again. The
        # first version stored only the graded verdict, which meant a one-line
        # addition to the report cost a full re-run to make the committed
        # artifact match the code that produces it.
        archive = RESULTS_DIR / f"{stamp}.json"
        archive.write_text(json.dumps(raw, indent=2) + "\n")
        REPORT_FILE.write_text(json.dumps(report, indent=2) + "\n")
        print(f"\nwrote {archive}")
        print(f"wrote {REPORT_FILE}  <- the gateway reads this")


if __name__ == "__main__":
    main()
