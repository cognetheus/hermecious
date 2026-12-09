"""The fixed low-risk predicate for simulated auto-replies (P6.5, ADR-035; version in `POLICY_VERSION`). Pure: no I/O.

It is necessary under **both** threshold modes (a human approval cannot override it), and no configuration can
loosen it: the owner's control only narrows the intents it accepts. `intent.v1` has no numeric score, so the only
graded signal is the categorical, uncalibrated `confidence`; every check below is evaluated on its own so that each
one can be shown to deny by itself.
"""

from dataclasses import dataclass

POLICY_VERSION = "auto-reply-policy-1.0"
# The intents the P6.2 proposer drafts for. Opt-out, human request, abusive and ambiguous are never eligible (a DB
# CHECK refuses them in a control as well).
DRAFTABLE_INTENTS = ("interested", "needs_details", "request_demo", "defer", "objection", "not_interested")
CODES = (
    "not_proposed", "abstained", "escalates", "not_current", "observation_missing", "observation_superseded",
    "classifier_version", "composer_version", "requires_human_review", "confidence_not_high", "safety_flag",
    "secondary_intent", "intent_mismatch", "intent_not_allowed", "intent_corrected", "unmatched_contact",
    "real_inbound",
)  # fmt: skip


@dataclass(frozen=True)
class Facts:
    """Everything the predicate reads, gathered by `service.facts` from the database (never message text)."""

    proposal_status: str
    recommended_action: str
    abstention_codes: tuple[str, ...]
    escalate: bool
    proposal_intent: str
    composer_version: str
    is_latest: bool
    stale: bool
    rejected: bool
    observation_id: str | None
    current_observation_id: str | None
    classifier_version: str | None
    requires_human_review: bool | None
    confidence: str | None
    safety_flags: tuple[str, ...]
    secondary_intents: tuple[str, ...]
    primary_intent: str | None
    latest_review_decision: str | None  # 'confirmed' | 'corrected' | None
    contact_matched: bool
    fixture_only: bool
    control_intents: tuple[str, ...]
    control_classifier_version: str
    control_composer_version: str
    code_classifier_version: str
    code_composer_version: str


def low_risk(f: Facts) -> list[str]:
    """Every failed check, in fixed order, each prefixed 'not_low_risk:'. [] means eligible."""
    failed = {
        "not_proposed": f.proposal_status != "proposed" or f.recommended_action != "review_draft",
        "abstained": bool(f.abstention_codes),
        "escalates": f.escalate,
        "not_current": not f.is_latest or f.stale or f.rejected,
        "observation_missing": f.observation_id is None,
        "observation_superseded": f.observation_id is not None and f.observation_id != f.current_observation_id,
        "classifier_version": f.classifier_version != f.code_classifier_version
        or f.code_classifier_version != f.control_classifier_version,
        "composer_version": f.composer_version != f.code_composer_version
        or f.code_composer_version != f.control_composer_version,
        "requires_human_review": f.requires_human_review is not False,  # unknown counts as required
        "confidence_not_high": f.confidence != "high",
        "safety_flag": bool(f.safety_flags),
        "secondary_intent": bool(f.secondary_intents),
        "intent_mismatch": f.primary_intent != f.proposal_intent,
        "intent_not_allowed": f.primary_intent not in f.control_intents or f.primary_intent not in DRAFTABLE_INTENTS,
        "intent_corrected": f.latest_review_decision == "corrected",  # deny-only use of an operator's correction
        "unmatched_contact": not f.contact_matched,
        "real_inbound": not f.fixture_only,  # fixtures mode alone does not prove the data is synthetic
    }
    return [f"not_low_risk:{code}" for code in CODES if failed[code]]
