"""P6.5 (ADR-035) AUTO-06/07/14 unit parts: the fixed low-risk predicate, the job pin and the no-provider pins."""

import ast
import dataclasses
import typing
from pathlib import Path
from typing import Any

import pytest

from app.autoreply import policy
from app.autoreply.policy import Facts, low_risk
from app.jobs import registry

API = Path(__file__).parents[2] / "app"
AUTOREPLY = API / "autoreply"


def passing(**over: Any) -> Facts:
    """A draft that passes every check; each case below changes exactly one fact."""
    values: dict[str, Any] = {
        "proposal_status": "proposed", "recommended_action": "review_draft", "abstention_codes": (),
        "escalate": False, "proposal_intent": "defer", "composer_version": "reply-rules-9", "is_latest": True,
        "stale": False, "rejected": False, "observation_id": "obs-1", "current_observation_id": "obs-1",
        "classifier_version": "intent-rules-9", "requires_human_review": False, "confidence": "high",
        "safety_flags": (), "secondary_intents": (), "primary_intent": "defer", "latest_review_decision": None,
        "contact_matched": True, "fixture_only": True, "control_intents": ("defer",),
        "control_classifier_version": "intent-rules-9", "control_composer_version": "reply-rules-9",
        "code_classifier_version": "intent-rules-9", "code_composer_version": "reply-rules-9",
    }  # fmt: skip
    values.update(over)
    return Facts(**values)


# One inconsistent fact per code: each check must deny on its own, even where checks overlap on purpose.
ALONE: dict[str, dict[str, Any]] = {
    "not_proposed": {"recommended_action": "manual_triage"},
    "abstained": {"abstention_codes": ("opt_out",)},
    "escalates": {"escalate": True},
    "not_current": {"stale": True},
    "observation_missing": {"observation_id": None, "current_observation_id": None},
    "observation_superseded": {"current_observation_id": "obs-2"},
    "classifier_version": {"classifier_version": "intent-rules-8"},
    "composer_version": {"composer_version": "reply-rules-8"},
    "requires_human_review": {"requires_human_review": True},
    "confidence_not_high": {"confidence": "medium"},
    "safety_flag": {"safety_flags": ("injection_attempt_suspected",)},
    "secondary_intent": {"secondary_intents": ("interested",)},
    "intent_mismatch": {"proposal_intent": "interested"},
    "intent_not_allowed": {"control_intents": ("interested",)},
    "intent_corrected": {"latest_review_decision": "corrected"},
    "unmatched_contact": {"contact_matched": False},
    "real_inbound": {"fixture_only": False},
}


def test_a_fully_low_risk_draft_passes_and_every_code_has_a_case() -> None:
    assert low_risk(passing()) == []
    assert set(ALONE) == set(policy.CODES) and len(policy.CODES) == 17


@pytest.mark.parametrize("code", list(ALONE))
def test_each_check_fails_alone(code: str) -> None:
    assert low_risk(passing(**ALONE[code])) == [f"not_low_risk:{code}"]


@pytest.mark.parametrize(
    ("over", "code"),
    [
        ({"proposal_status": "abstained"}, "not_proposed"),
        ({"is_latest": False}, "not_current"),
        ({"rejected": True}, "not_current"),
        ({"control_classifier_version": "intent-rules-8"}, "classifier_version"),
        ({"control_composer_version": "reply-rules-8"}, "composer_version"),
        ({"requires_human_review": None}, "requires_human_review"),  # unknown counts as required
        ({"confidence": None}, "confidence_not_high"),
    ],
)
def test_the_other_ways_each_check_fails(over: dict[str, Any], code: str) -> None:
    assert low_risk(passing(**over)) == [f"not_low_risk:{code}"]


def test_codes_come_in_the_fixed_order_and_a_safety_intent_is_never_allowed() -> None:
    many = passing(escalate=True, stale=True, fixture_only=False)
    assert low_risk(many) == ["not_low_risk:escalates", "not_low_risk:not_current", "not_low_risk:real_inbound"]
    for unsafe in ("opt_out", "human_request", "abusive", "ambiguous"):
        assert unsafe not in policy.DRAFTABLE_INTENTS
        found = low_risk(passing(primary_intent=unsafe, proposal_intent=unsafe, control_intents=(unsafe,)))
        assert found == ["not_low_risk:intent_not_allowed"]  # even if a control somehow named it


def test_jobspec_pin() -> None:
    """AUTO-07: never retried, never in production (ADR-035)."""
    spec = registry.REGISTRY[("conversation.auto_reply", 1)]
    assert spec.max_attempts == 1
    assert spec.environments == frozenset({"development", "test"})
    with pytest.raises(registry.PayloadRejected):
        registry.resolve("conversation.auto_reply", 1, "production")
    with pytest.raises(registry.PayloadRejected):  # no extra field, e.g. a recipient
        registry.validate_payload(spec, {"proposal_id": "00000000-0000-0000-0000-000000000001", "to": "x"})


def test_the_api_intent_allowlist_is_the_policy_allowlist() -> None:
    from app.inbox import routes  # noqa: PLC0415

    assert set(typing.get_args(routes.Intent)) == set(policy.DRAFTABLE_INTENTS)
    assert dataclasses.is_dataclass(Facts)


def _imports(path: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            found |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            found |= {node.module} | {f"{node.module}.{a.name}" for a in node.names}
    return found


def test_static_no_provider_path() -> None:
    """AUTO-14: nothing in app/autoreply can reach Meta, the egress client, the P4.5 simulator or a socket."""
    banned = ("app.whatsapp.transport", "app.egress", "app.simulations", "socket", "httpx", "requests", "urllib")
    files = sorted(AUTOREPLY.glob("*.py"))
    assert {p.name for p in files} >= {"service.py", "policy.py", "orchestrator.py", "transport.py", "models.py"}
    for path in files:
        imported = _imports(path)
        offending = [m for m in imported for b in banned if m == b or m.startswith(f"{b}.")]
        assert offending == [], (path.name, offending)
        assert "graph.facebook.com" not in path.read_text() and ".send_template(" not in path.read_text()
    assert _imports(AUTOREPLY / "transport.py") == {"uuid", "app.core.settings", "app.core.settings.Settings"}
    assert _imports(AUTOREPLY / "policy.py") == {"dataclasses", "dataclasses.dataclass"}  # pure: no I/O at all
