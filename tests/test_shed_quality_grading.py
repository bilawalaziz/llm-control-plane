"""The graders behind the shed-quality delta.

The delta is the number that decides whether shedding ships, so the functions
that produce it are the ones most worth distrusting. An eval that scores
generously reports a small delta, a small delta passes the gate, and the gateway
then downgrades traffic on the strength of a bug.

The specific generosity failures pinned here were all live once in this repo's
first eval: substring matching that scored ``120`` as ``12``, a hedged answer
naming both labels counted correct, and a comparison that included pairs it
should have excluded.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from evals.shed_quality import (
    Answer,
    Delta,
    ModelRun,
    compare,
    grade,
    normalise,
    sanity_check,
)

TASKS = json.loads((Path(__file__).parents[1] / "evals" / "shed_tasks.json").read_text())


def _answer(task_id: str, correct: bool, **kwargs) -> Answer:
    fields = {"output": "x" if correct else "y", "finish_reason": "stop"}
    fields.update(kwargs)
    return Answer(task_id=task_id, category="c", correct=correct, latency_s=0.0, **fields)


# -- the task file itself ----------------------------------------------------


def test_every_task_is_gradable():
    """A task whose grader does not exist would raise mid-run, after the GPU time.

    Cheap to check here, expensive to discover at task 97 of 120.
    """
    known = set(TASKS["graders"])
    ids = [t["id"] for t in TASKS["tasks"]]
    assert len(ids) == len(set(ids)), "duplicate task ids"
    for task in TASKS["tasks"]:
        assert task["grader"] in known, f"{task['id']} uses unknown grader"
        key = "expect_json" if task["grader"] == "json" else "expect"
        assert task.get(key), f"{task['id']} has no {key}"


def test_no_label_set_contains_a_label_inside_another():
    """A reject label that is part of an expect label makes the task unwinnable.

    ``not_spam`` vs ``spam`` was exactly this: the correct answer tokenises to
    ``not`` + ``spam``, the reject check finds ``spam``, and every correct answer
    scores zero. The category would have reported the cheap model at 0% on a task
    it answered perfectly. The labels are now disjoint words.
    """
    for task in TASKS["tasks"]:
        if task["grader"] != "label":
            continue
        for expected in task["expect"]:
            wanted = set(normalise(expected))
            for rejected in task.get("reject", []):
                assert not (wanted & set(normalise(rejected))), (
                    f"{task['id']}: reject {rejected!r} overlaps expect {expected!r}"
                )


def test_no_task_is_answerable_by_repeating_the_prompt():
    """A model that echoes the question must not score.

    The failure this prevents is a task whose expected answer appears in its own
    prompt -- 'Is 17 a prime number? Answer yes or no' is fine, but a task
    expecting '17' would be scored correct for any echo at all.
    """
    for task in TASKS["tasks"]:
        if task["grader"] != "contains":
            continue
        tokens = normalise(task["prompt"])
        for expected in task["expect"]:
            wanted = normalise(expected)
            echoed = any(
                tokens[i:i + len(wanted)] == wanted
                for i in range(len(tokens) - len(wanted) + 1)
            )
            assert not echoed, f"{task['id']} contains its own answer {expected!r}"


# -- contains ----------------------------------------------------------------


def _task(**kwargs) -> dict:
    base = {"id": "t", "category": "c", "grader": "contains", "expect": ["x"]}
    base.update(kwargs)
    return base


@pytest.mark.parametrize("output", ["12", "The answer is 12.", "12\n", "**12**"])
def test_contains_accepts_the_answer_however_it_is_dressed(output):
    assert grade(_task(expect=["12"]), output) is True


@pytest.mark.parametrize("output", ["120", "112", "1.2", "The answer is 121"])
def test_contains_is_not_a_substring_match(output):
    """``120`` is not a correct answer to a question whose answer is ``12``.

    Substring matching is the single most common way an eval overstates a small
    model: numbers are short, and short strings are inside long ones.
    """
    assert grade(_task(expect=["12"]), output) is False


def test_contains_accepts_any_listed_alias():
    task = _task(expect=["brasilia", "brasília"])
    assert grade(task, "Brasília") is True
    assert grade(task, "Brasilia") is True
    assert grade(task, "Rio de Janeiro") is False


def test_an_empty_answer_is_wrong():
    """A truncated or refused generation is a failure, not a skip.

    Under shedding this matters more than it looks: the cheaper model is the one
    more likely to emit nothing, and dropping empties from the denominator would
    hide exactly the regression being measured.
    """
    assert grade(_task(expect=["12"]), "") is False
    assert grade(_task(expect=["12"]), "   \n ") is False


# -- label -------------------------------------------------------------------


def test_label_requires_a_choice_not_a_mention():
    task = _task(grader="label", expect=["positive"], reject=["negative"])
    assert grade(task, "positive") is True
    assert grade(task, "The sentiment is positive.") is True
    assert grade(task, "It could be positive or negative depending on tone.") is False
    assert grade(task, "negative") is False


def test_label_handles_a_three_way_set():
    task = _task(grader="label", expect=["billing"], reject=["technical", "account"])
    assert grade(task, "Billing") is True
    assert grade(task, "billing, though it may be an account issue") is False


# -- one_word ----------------------------------------------------------------


def test_one_word_means_one_word():
    """These tasks test instruction-following, so a correct answer in prose fails.

    Deliberate: the thing being measured is whether a caller parsing a one-word
    reply can still parse it after the gateway sheds.
    """
    task = _task(grader="one_word", expect=["yes"])
    assert grade(task, "yes") is True
    assert grade(task, "Yes.") is True
    assert grade(task, "Yes, the sky is blue.") is False
    assert grade(task, "no") is False


# -- json --------------------------------------------------------------------


def test_json_tolerates_a_fence_but_not_a_wrong_value():
    task = _task(grader="json", expect_json={"result": 42})
    assert grade(task, '{"result": 42}') is True
    assert grade(task, '```json\n{"result": 42}\n```') is True
    assert grade(task, '{"result": 41}') is False
    assert grade(task, 'The result is 42.') is False


def test_json_extra_keys_pass_and_missing_keys_fail():
    task = _task(grader="json", expect_json={"name": "ada", "age": 36})
    assert grade(task, '{"name": "Ada", "age": 36, "note": "hi"}') is True
    assert grade(task, '{"name": "Ada"}') is False


def test_json_does_not_accept_one_for_true():
    """``True == 1`` in Python, and a model answering 1 has not answered.

    Without the explicit bool branch this passes, and the format category then
    scores a model that never emitted a boolean at all.
    """
    task = _task(grader="json", expect_json={"is_even": True})
    assert grade(task, '{"is_even": true}') is True
    assert grade(task, '{"is_even": 1}') is False
    assert grade(task, '{"is_even": false}') is False


# -- refusing to publish a broken run ----------------------------------------


def test_a_silent_model_stops_the_run_instead_of_scoring_zero():
    """This exact run happened, and the output looked like a result.

    Every response from the cheap arm came back empty because it is a reasoning
    model and the token budget was consumed by its preamble. The script graded
    all 115 as wrong and printed a 0.000 accuracy and a 74-point delta. Nothing
    on the page said the arm had not answered.
    """
    silent = ModelRun("small", [
        _answer(f"t{i}", False, output="", finish_reason="length") for i in range(20)
    ])
    with pytest.raises(SystemExit, match="broken run"):
        sanity_check(silent)


def test_truncated_answers_stop_the_run_even_when_they_are_not_empty():
    """A cut-off answer measures the budget, not the model."""
    cut = ModelRun("small", [
        _answer(f"t{i}", False, output="the answer is probably",
                finish_reason="length") for i in range(20)
    ])
    with pytest.raises(SystemExit, match="the budget"):
        sanity_check(cut)


def test_a_few_empties_are_tolerated():
    """A model that occasionally says nothing is a model result, not a fault.

    The threshold has to sit somewhere; the failure being guarded against is a
    whole arm going dark, not one task in twenty.
    """
    mostly_fine = ModelRun("small", [_answer(f"t{i}", True) for i in range(19)]
                           + [_answer("t19", False, output="", finish_reason="stop")])
    sanity_check(mostly_fine)


# -- what "cheaper" means ----------------------------------------------------


def test_cheaper_per_answer_compares_cost_and_not_token_counts():
    """Two models can bill the same tokens at very different rates.

    The gate used to compare raw token counts. On this rate card `llama3.2:1b`
    and `llama3.2:3b` both answer a short question in three tokens while the
    larger charges 64% more for each, so the token comparison came out a tie and
    the gate refused a target that is genuinely 39% cheaper — for a reason that
    had nothing to do with money.
    """
    small = ModelRun("llama3.2:1b", [
        _answer(f"t{i}", True, completion_tokens=3) for i in range(5)
    ])
    large = ModelRun("llama3.2:3b", [
        _answer(f"t{i}", True, completion_tokens=3) for i in range(5)
    ])

    assert small.median_tokens() == large.median_tokens(), (
        "the premise of this test is that the token counts tie"
    )
    assert small.median_answer_usd() < large.median_answer_usd()


def test_a_verbose_cheap_model_is_not_cheaper_per_answer():
    """The condition that disqualified this repo's declared cheap tier.

    Cheaper per 1000 tokens is not cheaper per answer when the model spends
    hundreds of them thinking before it starts.
    """
    verbose = ModelRun("qwen3.5:0.8b", [
        _answer(f"t{i}", True, completion_tokens=134) for i in range(5)
    ])
    terse = ModelRun("llama3.2:1b", [
        _answer(f"t{i}", True, completion_tokens=3) for i in range(5)
    ])

    assert verbose.median_answer_usd() > terse.median_answer_usd()


# -- the statistic -----------------------------------------------------------


def test_the_delta_is_paired():
    """Only disagreements move the number.

    Two runs that are each 60% accurate but wrong on different tasks have a
    delta of zero and a wide interval; two that agree everywhere have a delta of
    zero and no interval at all. An unpaired comparison cannot tell those apart.
    """
    expensive = ModelRun("big", [_answer("a", True), _answer("b", True), _answer("c", False)])
    cheap = ModelRun("small", [_answer("a", True), _answer("b", False), _answer("c", False)])

    delta = compare(expensive, cheap)
    assert (delta.only_expensive, delta.only_cheap) == (1, 0)
    assert delta.both_right == 1 and delta.both_wrong == 1
    assert delta.point == pytest.approx(1 / 3)


def test_a_cheaper_model_that_wins_a_task_reduces_the_delta():
    """Smaller is not uniformly worse, and the arithmetic has to admit it."""
    expensive = ModelRun("big", [_answer("a", True), _answer("b", False)])
    cheap = ModelRun("small", [_answer("a", False), _answer("b", True)])

    delta = compare(expensive, cheap)
    assert (delta.only_expensive, delta.only_cheap) == (1, 1)
    assert delta.point == 0.0


def test_a_smaller_sample_widens_the_interval():
    """The property the gate depends on.

    Because the gate reads the interval's upper bound, an under-powered run
    fails it. That is the intended direction: measuring less must not make
    shedding easier to turn on.
    """
    small = Delta(n=20, both_right=14, both_wrong=2, only_expensive=3, only_cheap=1)
    large = Delta(n=200, both_right=140, both_wrong=20, only_expensive=30, only_cheap=10)

    assert small.point == pytest.approx(large.point)
    assert small.upper > large.upper


def test_perfect_agreement_has_no_uncertainty():
    delta = Delta(n=50, both_right=40, both_wrong=10, only_expensive=0, only_cheap=0)
    assert delta.point == 0.0
    assert delta.stderr == 0.0
    assert delta.mcnemar_p() == 1.0


def test_mcnemar_is_two_sided_and_symmetric():
    lopsided = Delta(n=100, both_right=80, both_wrong=10, only_expensive=10, only_cheap=0)
    mirrored = Delta(n=100, both_right=80, both_wrong=10, only_expensive=0, only_cheap=10)

    assert lopsided.mcnemar_p() == pytest.approx(mirrored.mcnemar_p())
    assert lopsided.mcnemar_p() < 0.01
    assert Delta(n=100, both_right=80, both_wrong=10,
                 only_expensive=6, only_cheap=4).mcnemar_p() > 0.5
