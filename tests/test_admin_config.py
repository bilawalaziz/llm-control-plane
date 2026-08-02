"""The admin surface's model: validating a document, and saying what it changes.

Everything here is two strings and a verdict. It needs no Postgres, no Redis and
no gateway, which is why ``propose`` takes the running policy and store rather
than the service that holds them -- a function that needed a live gateway to
compare two documents could only be tested through one.

The request path is exercised in ``test_admin_surface.py``. What matters here is
that the preview is *right*: an impact table that under-reports is worse than no
impact table, because it is read as a promise that nothing else moved.
"""

from __future__ import annotations

import json

import pytest

from llm_control_plane.admin import (
    AdminError,
    build_policy,
    build_principals,
    propose,
    verdict,
    write_atomic,
)
from llm_control_plane.config import Settings
from llm_control_plane.policy import PolicyEngine
from llm_control_plane.principals import PrincipalStore

MODELS = ("cheap-model", "mid-model")

PRINCIPALS = json.dumps(
    [
        {
            "subject": "acme-prod",
            "tenant_id": "acme",
            "monthly_usd_quota": 100.0,
            "allowed_models": ["cheap-model", "mid-model"],
        },
        {
            "subject": "smallco-key",
            "tenant_id": "smallco",
            "monthly_usd_quota": 5.0,
            "allowed_models": ["cheap-model"],
            "max_output_tokens": 256,
        },
    ],
    indent=2,
)

POLICY = """\
# A comment that has to survive a round trip.
version: 1
rules:
  - id: acme-everything
    effect: allow
    match:
      tenants: [acme]
      models: ["*"]
    constraints:
      max_output_tokens: 1024
  - id: smallco-cheap-only
    effect: allow
    match:
      tenants: [smallco]
      models: ["cheap-model"]
    constraints:
      max_output_tokens: 256
"""


def _settings(tmp_path, **kwargs) -> Settings:
    base = {
        "policy_file": str(tmp_path / "policy.yaml"),
        "principals_file": str(tmp_path / "principals.json"),
        "max_output_tokens_cap": 512,
        "default_max_in_flight": 0,
        "routing_policy": "cheapest",
    }
    base.update(kwargs)
    return Settings(**base)


def _laid_out(tmp_path, policy: str | None = POLICY, principals: str = PRINCIPALS) -> Settings:
    """Write both documents to disk and return settings pointing at them."""
    if policy is not None:
        (tmp_path / "policy.yaml").write_text(policy)
    (tmp_path / "principals.json").write_text(principals)
    return _settings(tmp_path)


def _running(policy: str | None = POLICY, principals: str = PRINCIPALS):
    engine = PolicyEngine.from_text(policy, "running") if policy is not None else None
    return engine, PrincipalStore.from_dicts(json.loads(principals))


def _propose(settings, running, *, policy_text=None, principals_text=None):
    engine, store = running
    return propose(
        settings,
        engine,
        store,
        MODELS,
        policy_text=policy_text,
        principals_text=principals_text,
    )


# -- parsing, and what counts as a refusal -----------------------------------


def test_a_blank_policy_document_is_the_legacy_path_not_an_empty_policy():
    """Absent and empty mean opposite things, and only one of them is a refusal.

    An empty *document* parses to zero rules, and zero rules denies everything --
    ``no match is a deny``. No document at all falls back to the per-principal
    allow-list and denies nothing on its own. An operator who clears the box is
    asking for the second; treating it as the first would revoke every
    entitlement in the deployment on a keystroke.
    """
    assert build_policy("", "policy") is None
    assert build_policy("   \n ", "policy") is None

    empty_document = build_policy("rules: []", "policy")
    assert empty_document is not None
    assert not empty_document.evaluate("acme-prod", "acme", "cheap-model").allowed


def test_a_policy_that_does_not_parse_is_an_error_the_operator_can_read():
    with pytest.raises(AdminError) as excinfo:
        build_policy("rules: [ unclosed", "config/policy.yaml")
    assert "config/policy.yaml" in str(excinfo.value)


def test_an_unknown_constraint_is_refused_rather_than_ignored():
    """``Constraints`` forbids extras, and this is the surface where that pays.

    A typed ceiling that silently does nothing is the worst outcome available: the
    file says the limit is set, the panel says the limit is set, and the gateway
    enforces nothing.
    """
    with pytest.raises(AdminError) as excinfo:
        build_policy(
            "rules:\n  - id: r\n    effect: allow\n    constraints:\n      max_ouput_tokens: 10\n",
            "policy",
        )
    assert "max_ouput_tokens" in str(excinfo.value)


def test_a_principal_store_that_is_not_a_list_says_so():
    with pytest.raises(AdminError) as excinfo:
        build_principals('{"acme": {}}', "principals.json")
    assert "array" in str(excinfo.value)


def test_a_principal_missing_a_required_field_names_the_field():
    with pytest.raises(AdminError) as excinfo:
        build_principals('[{"tenant_id": "acme", "monthly_usd_quota": 1}]', "principals.json")
    assert "subject" in str(excinfo.value)


def test_an_empty_principal_store_is_refused():
    """It parses, and it locks every caller out of the gateway.

    ``PrincipalStore.from_dicts([])`` is valid JSON and a valid store, so nothing
    below this layer would object -- and the result is a deployment where every
    token resolves to an unknown principal. It is only ever a mistake, so it is
    refused here rather than previewed as "every credential removed".
    """
    for text in ("[]", "   "):
        with pytest.raises(AdminError):
            build_principals(text, "principals.json")


# -- what a verdict says -----------------------------------------------------


def test_a_ceiling_is_reported_as_enforced_not_as_written(tmp_path):
    """The rule says 1024; the service-wide cap says 512. 512 is what happens.

    ``service.py`` takes the smallest of the request, the cap and the tightest of
    (entitlement, rule). A panel that echoed the number in the YAML back would be
    reporting a ceiling nobody enforces, which is the same defect the tenant
    drill-down avoids by resolving limits through the service.
    """
    settings = _settings(tmp_path)
    engine, store = _running()
    v = verdict(settings, engine, store.principals["acme-prod"], "mid-model")
    assert v.allowed
    assert v.max_output_tokens == 512


def test_a_refused_pair_carries_no_ceilings(tmp_path):
    """Ceilings on a denied pair describe traffic that never runs."""
    settings = _settings(tmp_path)
    engine, store = _running()
    v = verdict(settings, engine, store.principals["smallco-key"], "mid-model")
    assert not v.allowed
    assert v.max_output_tokens is None
    assert v.max_in_flight is None
    assert v.routing_policy is None
    assert "smallco-key" in v.reason or v.rule_id


def test_a_rule_beats_the_entitlement_on_routing_and_ties_on_numbers(tmp_path):
    """``tighten`` resolves routing as "first one stated", and the rule states first.

    Which is the order ``service.py:545`` resolves them in -- the rule, then the
    principal, then the service default. The numeric fields intersect, so they do
    not care about the order, but routing_policy does and would silently invert
    if the two were composed the other way round.
    """
    settings = _settings(tmp_path)
    principals = json.dumps(
        [
            {
                "subject": "acme-prod",
                "tenant_id": "acme",
                "monthly_usd_quota": 100.0,
                "allowed_models": ["cheap-model"],
                "routing_policy": "quality",
                "max_in_flight": 8,
            }
        ]
    )
    policy = """
rules:
  - id: acme
    effect: allow
    match: {tenants: [acme]}
    constraints:
      routing_policy: fastest
      max_in_flight: 2
"""
    engine, store = _running(policy, principals)
    v = verdict(settings, engine, store.principals["acme-prod"], "cheap-model")
    assert v.routing_policy == "fastest"
    assert v.max_in_flight == 2


# -- the impact table --------------------------------------------------------


def test_a_proposal_that_changes_nothing_reports_nothing(tmp_path):
    settings = _laid_out(tmp_path)
    result = _propose(settings, _running(), policy_text=POLICY, principals_text=PRINCIPALS)
    assert result.valid
    assert result.changed == ()
    assert result.diffs == {"policy": "", "principals": ""}
    assert result.decisions == []
    assert result.entitlements == []
    assert result.drift == ()


def test_omitting_a_document_leaves_that_file_alone(tmp_path):
    """``None`` is "do not touch", which is different from an empty string.

    A panel changing only the policy must not have to echo back a principal store
    it never showed the operator -- and if ``None`` were read as "clear it", that
    round trip would be the only thing standing between a policy edit and a
    gateway with no credentials in it.
    """
    settings = _laid_out(tmp_path)
    result = _propose(settings, _running(), policy_text=POLICY.replace("1024", "128"))
    assert result.valid
    assert result.changed == ("policy",)
    assert result.diffs["principals"] == ""


def test_the_table_reports_the_pair_a_narrowed_rule_actually_narrows(tmp_path):
    settings = _laid_out(tmp_path)
    narrowed = POLICY.replace('models: ["*"]', 'models: ["cheap-model"]')

    result = _propose(settings, _running(), policy_text=narrowed)

    assert result.valid
    changed = {(c.subject, c.model) for c in result.decisions}
    assert changed == {("acme-prod", "mid-model")}
    (change,) = result.decisions
    assert change.before.allowed
    assert not change.after.allowed
    assert change.tenant_id == "acme"


def test_a_ceiling_change_is_reported_even_though_both_sides_are_allowed(tmp_path):
    """The pair a diff-only view loses.

    ``allow`` before and ``allow`` after: a table keyed on the verdict alone
    reports nothing, and the operator reads that as "this rule change had no
    effect" while every acme request quietly halves its output budget.
    """
    settings = _laid_out(tmp_path)
    tightened = POLICY.replace("max_output_tokens: 1024", "max_output_tokens: 128")

    result = _propose(settings, _running(), policy_text=tightened)

    assert [(c.subject, c.model) for c in result.decisions] == [
        ("acme-prod", "cheap-model"),
        ("acme-prod", "mid-model"),
    ]
    for change in result.decisions:
        assert change.before.allowed and change.after.allowed
        assert change.before.max_output_tokens == 512
        assert change.after.max_output_tokens == 128


def test_the_table_covers_only_the_models_this_process_serves(tmp_path):
    """A rule about a model no enabled backend runs cannot change a decision.

    ``entitlements`` iterates the *served* models, so a grant for something this
    deployment does not run is refused by the router rather than by policy.
    Listing it as an impact would promise an effect that will not happen --
    ``LCP_ENABLED_BACKENDS`` deliberately runs two of the three declared tiers on
    this host, so writing one file for several deployments is normal.
    """
    settings = _laid_out(tmp_path)
    with_absent_model = POLICY.replace(
        'models: ["cheap-model"]', 'models: ["cheap-model", "not-served"]'
    )

    result = _propose(settings, _running(), policy_text=with_absent_model)

    assert result.models == MODELS
    assert "not-served" not in {c.model for c in result.decisions}


def test_turning_the_policy_file_on_is_called_out_as_a_mode_change(tmp_path):
    """The largest change this surface can make, and the least visible in a diff.

    Going from no policy file to one makes every ``allowed_models`` list in the
    principal store stop being consulted. The per-pair rows show the
    consequences; nothing in them says why.
    """
    settings = _laid_out(tmp_path, policy=None)
    result = _propose(settings, _running(policy=None), policy_text=POLICY)

    assert result.valid
    assert "allow-list stops being consulted" in result.mode_change

    back_again = _propose(settings, _running(), policy_text="")
    assert "rules stop being consulted" in back_again.mode_change


def test_an_edit_nobody_applied_is_reported_as_drift(tmp_path):
    """Disk and memory disagree, so the diff and the impact describe different bases.

    The diff is against the file, because that is what gets overwritten. The
    impact is against what is running, because that is what changes for callers.
    When somebody edited the file and never applied it, those are two different
    baselines and the operator has to be told rather than shown one of them.
    """
    settings = _laid_out(tmp_path)
    (tmp_path / "policy.yaml").write_text(
        POLICY.replace("max_output_tokens: 1024", "max_output_tokens: 64")
    )

    result = _propose(settings, _running(), principals_text=PRINCIPALS)

    assert result.valid
    assert result.drift == ("policy",)


def test_a_file_on_disk_that_does_not_parse_is_drift_too(tmp_path):
    """Whatever is running cannot have come from it.

    This is where an operator most needs telling, and it is the case a check
    written only on the valid path misses: the proposal is refused because the
    document does not parse, and without this the page would report the refusal
    with no hint that the file it is showing was never the one deciding traffic.
    """
    settings = _laid_out(tmp_path)
    (tmp_path / "policy.yaml").write_text("rules: [ unclosed")

    result = _propose(settings, _running(), principals_text=PRINCIPALS)

    assert not result.valid
    assert result.drift == ("policy",)


def test_adding_and_removing_a_credential_are_both_reported(tmp_path):
    settings = _laid_out(tmp_path)
    replaced = json.dumps(
        [
            {
                "subject": "acme-prod",
                "tenant_id": "acme",
                "monthly_usd_quota": 100.0,
                "allowed_models": ["cheap-model", "mid-model"],
            },
            {
                "subject": "newcomer",
                "tenant_id": "acme",
                "monthly_usd_quota": 1.0,
                "allowed_models": ["cheap-model"],
            },
        ]
    )

    result = _propose(settings, _running(), principals_text=replaced)

    exists = {(c.subject, c.after) for c in result.entitlements if c.field == "exists"}
    assert exists == {("newcomer", True), ("smallco-key", False)}


def test_an_entitlement_change_names_the_field_that_moved(tmp_path):
    settings = _laid_out(tmp_path)
    richer = PRINCIPALS.replace('"monthly_usd_quota": 5.0', '"monthly_usd_quota": 50.0')

    result = _propose(settings, _running(), principals_text=richer)

    assert [(c.subject, c.field, c.before, c.after) for c in result.entitlements] == [
        ("smallco-key", "monthly_usd_quota", 5.0, 50.0)
    ]


def test_a_removed_credential_gets_no_per_model_rows(tmp_path):
    """It would describe a situation that cannot arise.

    A principal that is not in the store fails authentication outright, so
    "``smallco-key`` may no longer use ``cheap-model``" is true but beside the
    point, and it buries the one row that matters -- the credential is gone.
    """
    settings = _laid_out(tmp_path)
    only_acme = json.dumps(
        [
            {
                "subject": "acme-prod",
                "tenant_id": "acme",
                "monthly_usd_quota": 100.0,
                "allowed_models": ["cheap-model", "mid-model"],
            }
        ]
    )

    result = _propose(settings, _running(), principals_text=only_acme)

    assert "smallco-key" not in {c.subject for c in result.decisions}
    assert ("smallco-key", "exists") in {(c.subject, c.field) for c in result.entitlements}


def test_an_invalid_document_produces_errors_and_no_impact(tmp_path):
    """No half-answer: an impact table computed from one good document and one bad
    one would describe a configuration nobody asked for."""
    settings = _laid_out(tmp_path)
    result = _propose(settings, _running(), principals_text="{not json")

    assert not result.valid
    assert result.errors
    assert result.decisions == []
    assert result.entitlements == []
    # The diff still renders. Seeing what you typed is how you find the typo.
    assert result.diffs["principals"]


def test_an_unlimited_quota_survives_being_serialised(tmp_path):
    """``json.dumps`` renders infinity as a bare ``Infinity`` token no parser owes
    you, including the browser's. It is carried as null and read as "none"."""
    settings = _laid_out(tmp_path)
    unlimited = PRINCIPALS.replace('"monthly_usd_quota": 5.0', '"monthly_usd_quota": 1e400')

    result = _propose(settings, _running(), principals_text=unlimited)

    payload = json.loads(json.dumps(result.to_dict()))
    (change,) = [c for c in payload["entitlements"] if c["field"] == "monthly_usd_quota"]
    assert change["after"] is None


# -- writing -----------------------------------------------------------------


def test_the_text_written_is_the_text_given(tmp_path):
    """Byte for byte, comments and all.

    The document is parsed to check it and never re-serialised from the parsed
    form: a YAML round trip discards every comment and reorders every key, and in
    ``config/policy.example.yaml`` the comments are where the semantics are
    explained. The first edit would produce a diff nobody could review.
    """
    path = tmp_path / "policy.yaml"
    write_atomic(path, POLICY)
    assert path.read_text() == POLICY
    assert "# A comment that has to survive a round trip." in path.read_text()


def test_the_backup_holds_what_was_there_before(tmp_path):
    path = tmp_path / "policy.yaml"
    path.write_text(POLICY)

    backup = write_atomic(path, "rules: []\n")

    assert backup is not None
    from pathlib import Path

    assert Path(backup).read_text() == POLICY
    assert path.read_text() == "rules: []\n"


def test_a_file_that_did_not_exist_leaves_no_backup(tmp_path):
    """There is nothing to preserve, and an empty ``.bak`` would read as one."""
    assert write_atomic(tmp_path / "policy.yaml", POLICY) is None


def test_nothing_temporary_is_left_behind(tmp_path):
    """The write goes through a temp file in the same directory so the replace is
    atomic. A leftover would sit next to the policy file looking like one."""
    path = tmp_path / "policy.yaml"
    write_atomic(path, POLICY)
    write_atomic(path, "rules: []\n")

    stray = [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")]
    assert stray == []
