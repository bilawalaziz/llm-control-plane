"""The policy evaluator.

Every test here is a statement about what the *semantics* are, because that is
the part an off-the-shelf engine would have hidden. The four that matter:

* an explicit deny cannot be defeated by adding an allow,
* nothing is permitted by default,
* overlapping allows tighten each other rather than relaxing,
* a malformed file is fatal, never "no policy".
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from llm_control_plane.policy import (
    DEFAULT_DENY,
    Constraints,
    PolicyDocument,
    PolicyEngine,
    PolicyError,
)


def engine(*rules: dict) -> PolicyEngine:
    return PolicyEngine(PolicyDocument.model_validate({"rules": list(rules)}))


def write(tmp_path, text: str):
    path = tmp_path / "policy.yaml"
    path.write_text(text)
    return path


# -- default deny ------------------------------------------------------------


def test_an_empty_policy_permits_nothing():
    """A truncated file must not read as a total-access grant."""
    decision = engine().evaluate("acme-prod", "acme", "llama3.2:1b")
    assert decision.allowed is False
    assert decision.rule_id == DEFAULT_DENY


def test_a_denial_always_names_a_rule():
    """A denial nobody can attribute is one nobody can act on."""
    decision = engine().evaluate("acme-prod", "acme", "llama3.2:1b")
    assert decision.rule_id
    assert "llama3.2:1b" in decision.reason


def test_a_model_outside_every_rule_is_denied():
    allowed = engine({"id": "r", "match": {"models": ["llama3.2:1b"]}})
    assert allowed.evaluate("acme-prod", "acme", "phi3:mini").allowed is False


# -- deny beats allow --------------------------------------------------------


def test_an_explicit_deny_beats_an_allow_written_before_it():
    policy = engine(
        {"id": "allow-all-models", "effect": "allow", "match": {"models": ["phi3:mini"]}},
        {"id": "deny-batch", "effect": "deny", "match": {"subjects": ["acme-batch"]}},
    )
    assert policy.evaluate("acme-batch", "acme", "phi3:mini").allowed is False


def test_an_explicit_deny_beats_an_allow_written_after_it():
    """Order must not decide the outcome.

    First-match-wins makes the meaning of a file depend on where somebody pasted
    a line, and makes "is this principal still denied?" unanswerable without
    reading every rule in sequence.
    """
    policy = engine(
        {"id": "deny-batch", "effect": "deny", "match": {"subjects": ["acme-batch"]}},
        {"id": "allow-all-models", "effect": "allow", "match": {"models": ["phi3:mini"]}},
    )
    decision = policy.evaluate("acme-batch", "acme", "phi3:mini")
    assert decision.allowed is False
    assert decision.rule_id == "deny-batch"


def test_a_deny_for_one_model_does_not_deny_the_others():
    policy = engine(
        {"id": "allow-acme", "effect": "allow", "match": {"tenants": ["acme"]}},
        {
            "id": "no-expensive",
            "effect": "deny",
            "match": {"tenants": ["acme"], "models": ["phi3:mini"]},
        },
    )
    assert policy.evaluate("acme-prod", "acme", "phi3:mini").allowed is False
    assert policy.evaluate("acme-prod", "acme", "llama3.2:1b").allowed is True


# -- matching ----------------------------------------------------------------


def test_an_omitted_match_field_matches_everything():
    policy = engine({"id": "open", "effect": "allow", "match": {"models": ["m"]}})
    assert policy.evaluate("anyone", "any-tenant", "m").allowed is True


def test_a_tenant_rule_covers_every_subject_in_it():
    """A rule written against a tenant keeps applying when a new key is issued."""
    policy = engine({"id": "acme", "effect": "allow", "match": {"tenants": ["acme"]}})
    assert policy.evaluate("acme-prod", "acme", "m").allowed is True
    assert policy.evaluate("acme-brand-new-key", "acme", "m").allowed is True
    assert policy.evaluate("someone-else", "other", "m").allowed is False


def test_a_wildcard_is_explicit_rather_than_implied():
    policy = engine({"id": "all", "effect": "allow", "match": {"models": ["*"]}})
    assert policy.evaluate("s", "t", "anything-at-all").allowed is True


# -- constraints intersect ---------------------------------------------------


def test_overlapping_allows_take_the_tighter_ceiling():
    """A permission system where every edit widens access is not one.

    Taking the maximum would mean adding a rule could only ever escalate.
    """
    policy = engine(
        {
            "id": "generous",
            "effect": "allow",
            "match": {"tenants": ["acme"]},
            "constraints": {"max_output_tokens": 1024},
        },
        {
            "id": "strict",
            "effect": "allow",
            "match": {"subjects": ["acme-batch"]},
            "constraints": {"max_output_tokens": 256},
        },
    )
    decision = policy.evaluate("acme-batch", "acme", "m")
    assert decision.allowed is True
    assert decision.constraints.max_output_tokens == 256


def test_a_constraint_absent_from_one_rule_is_taken_from_the_other():
    policy = engine(
        {
            "id": "a",
            "effect": "allow",
            "match": {"tenants": ["acme"]},
            "constraints": {"max_output_tokens": 512},
        },
        {
            "id": "b",
            "effect": "allow",
            "match": {"tenants": ["acme"]},
            "constraints": {"max_in_flight": 4},
        },
    )
    constraints = policy.evaluate("acme-prod", "acme", "m").constraints
    assert constraints.max_output_tokens == 512
    assert constraints.max_in_flight == 4


def test_tighten_is_symmetric_on_numbers():
    left = Constraints(max_output_tokens=100, max_in_flight=5)
    right = Constraints(max_output_tokens=50, max_in_flight=None)
    assert left.tighten(right).max_output_tokens == 50
    assert right.tighten(left).max_output_tokens == 50
    assert left.tighten(right).max_in_flight == 5


def test_a_rate_limit_cannot_be_expressed_as_policy():
    """Not an omission: the rate limit runs before the model is known.

    It is checked immediately after auth, because the resource it bounds is the
    gateway itself. Every rule here matches on (subject, tenant, model), so a
    per-model rate limit could only be applied after the stage that enforces it
    had already run -- a setting that reads as enforced and is not.
    """
    with pytest.raises(ValidationError):
        Constraints(requests_per_second=5.0)


def test_a_denied_principal_carries_no_constraints():
    """A deny has nothing to constrain, and an inherited ceiling would confuse."""
    decision = engine().evaluate("s", "t", "m")
    assert decision.constraints == Constraints()


# -- the file ----------------------------------------------------------------


def test_a_valid_file_loads(tmp_path):
    path = write(
        tmp_path,
        """
version: 1
description: test policy
rules:
  - id: acme-standard
    description: acme may use the cheap tier
    effect: allow
    match:
      tenants: [acme]
      models: ["llama3.2:1b"]
    constraints:
      max_output_tokens: 512
""",
    )
    policy = PolicyEngine.from_file(path)
    decision = policy.evaluate("acme-prod", "acme", "llama3.2:1b")
    assert decision.allowed is True
    assert decision.rule_id == "acme-standard"
    assert decision.constraints.max_output_tokens == 512


def test_malformed_yaml_is_fatal_rather_than_ignored(tmp_path):
    """A gateway that started having silently ignored its rules is worse than
    one that refused to start."""
    path = write(tmp_path, "rules: [ unclosed")
    with pytest.raises(PolicyError):
        PolicyEngine.from_file(path)


def test_an_unknown_effect_is_rejected(tmp_path):
    path = write(
        tmp_path,
        """
rules:
  - id: typo
    effect: permit
""",
    )
    with pytest.raises(PolicyError):
        PolicyEngine.from_file(path)


def test_an_unknown_field_is_rejected_rather_than_ignored(tmp_path):
    """A misspelled key that is silently dropped is a rule that does not apply.

    ``constraint:`` instead of ``constraints:`` would otherwise parse fine and
    grant unrestricted access, which is the exact shape of the mistake worth
    being loud about.
    """
    path = write(
        tmp_path,
        """
rules:
  - id: oops
    effect: allow
    constraint:
      max_output_tokens: 10
""",
    )
    with pytest.raises(PolicyError):
        PolicyEngine.from_file(path)


def test_duplicate_rule_ids_are_rejected(tmp_path):
    """Ids are how a decision is explained later; two of them makes that ambiguous."""
    path = write(
        tmp_path,
        """
rules:
  - id: same
    effect: allow
  - id: same
    effect: deny
""",
    )
    with pytest.raises(PolicyError):
        PolicyEngine.from_file(path)


def test_an_empty_file_parses_and_denies_everything(tmp_path):
    """Distinct from a malformed one: this is a valid statement of "nothing"."""
    path = write(tmp_path, "")
    policy = PolicyEngine.from_file(path)
    assert policy.evaluate("s", "t", "m").allowed is False


# -- the router's view -------------------------------------------------------


def test_permitted_models_filters_and_preserves_order():
    policy = engine(
        {
            "id": "cheap-only",
            "effect": "allow",
            "match": {"models": ["qwen3.5:0.8b", "llama3.2:1b"]},
        },
    )
    permitted = policy.permitted_models("s", "t", ("phi3:mini", "llama3.2:1b", "qwen3.5:0.8b"))
    assert permitted == ("llama3.2:1b", "qwen3.5:0.8b")


# -- delegation attenuates ---------------------------------------------------


def test_a_delegate_gets_the_intersection_not_its_own_grant():
    """The property the whole feature exists for.

    The agent's own rule permits both models. Its delegator is permitted only
    one. The agent must end up with one.
    """
    policy = engine(
        {"id": "agent-broad", "effect": "allow", "match": {"subjects": ["agent"]}},
        {
            "id": "user-narrow",
            "effect": "allow",
            "match": {"subjects": ["user"], "models": ["cheap"]},
        },
    )
    assert policy.evaluate_delegated("agent", "t", "cheap", "user").allowed is True
    assert policy.evaluate_delegated("agent", "t", "expensive", "user").allowed is False
    # ...and without the delegation the agent would have had it.
    assert policy.evaluate("agent", "t", "expensive").allowed is True


def test_a_delegate_cannot_escalate_by_adding_rules_to_itself():
    """No rule written on the delegate can widen the delegator's grant.

    The delegator's decision is evaluated independently and then intersected, so
    the delegate's rules are an input to one side of an AND, never to both.
    """
    policy = engine(
        {"id": "agent-everything", "effect": "allow", "match": {"models": ["*"]}},
        {"id": "user-denied", "effect": "deny", "match": {"subjects": ["user"]}},
    )
    decision = policy.evaluate_delegated("agent", "t", "anything", "user")
    assert decision.allowed is False
    assert "delegator" in decision.reason


def test_delegated_constraints_take_the_tighter_ceiling():
    policy = engine(
        {
            "id": "agent",
            "effect": "allow",
            "match": {"subjects": ["agent"]},
            "constraints": {"max_output_tokens": 4096},
        },
        {
            "id": "user",
            "effect": "allow",
            "match": {"subjects": ["user"]},
            "constraints": {"max_output_tokens": 128},
        },
    )
    decision = policy.evaluate_delegated("agent", "t", "m", "user")
    assert decision.allowed is True
    assert decision.constraints.max_output_tokens == 128


def test_a_delegated_allow_names_both_rules():
    """ "Which rule allowed this" has two answers under delegation."""
    policy = engine(
        {"id": "agent-rule", "effect": "allow", "match": {"subjects": ["agent"]}},
        {"id": "user-rule", "effect": "allow", "match": {"subjects": ["user"]}},
    )
    decision = policy.evaluate_delegated("agent", "t", "m", "user")
    assert decision.rule_id == "agent-rule|via:user-rule"


def test_no_delegation_evaluates_exactly_as_a_direct_call():
    """The delegated path is the direct path intersected, not a second one."""
    policy = engine({"id": "r", "effect": "allow", "match": {"subjects": ["agent"]}})
    direct = policy.evaluate("agent", "t", "m")
    delegated = policy.evaluate_delegated("agent", "t", "m", None)
    assert (delegated.allowed, delegated.rule_id) == (direct.allowed, direct.rule_id)
