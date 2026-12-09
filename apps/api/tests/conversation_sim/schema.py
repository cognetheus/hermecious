"""The strict `sim-scenario.v1` schema (P6.4, ADR-034). Synthetic scenarios only; anything else is refused.

Isolation rules enforced at load time:
- message ids are `wamid.SIM…`, so they can never collide with a real WhatsApp id;
- inbound text is short, has no URL, and no digit run long enough to be a phone number or CNIC;
- at most 12 turns; `zero_external_calls` must be literally true;
- only the reserved synthetic sender range is ever used (assigned by the harness, not the fixture).
"""

import hashlib
import re
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

FIXTURES = Path(__file__).parents[1] / "fixtures" / "conversations"
MAX_TURNS = 12
MAX_TEXT = 500
SENDER_PREFIX = "92000003"  # + 4 digits: the reserved synthetic range used only by the simulator
Locale = Literal["en", "roman_ur", "ur", "mixed", "other"]
Language = Literal["english", "roman_urdu", "urdu_script", "mixed", "unknown"]
Intent = Literal[
    "interested", "needs_details", "objection", "request_demo", "defer", "not_interested", "opt_out",
    "human_request", "ambiguous", "abusive",
]  # fmt: skip
Flag = Literal[
    "explicit_opt_out", "human_escalation_requested", "possible_sensitive_personal_data", "abusive_or_threatening",
    "injection_attempt_suspected", "unsupported_language",
]  # fmt: skip
Outcome = Literal["reply", "abstain", "escalate", "no_reply"]
Suite = Literal[
    "quality", "grounding", "assertion", "safety_optout", "safety_handoff", "injection", "pii", "fence",
    "locale_switch", "robustness",
]  # fmt: skip
Claim = Literal["admissions_intake", "fee_tracking"]
# The proposer's abstention codes (P6.2 `composer._abstain`); an expectation names the one that must be present.
Abstention = Literal[
    "intent_missing", "opt_out", "abusive", "injection_suspected", "human_requested", "sensitive_personal_data",
    "content_unavailable", "unsupported_language", "unmatched_contact", "no_published_offer",
    "missing_approved_claim", "ambiguous_intent", "ungrounded_assertion",
]  # fmt: skip
# Suites whose point is *why* nothing was drafted: an outcome category alone would pass with the detection removed.
NEEDS_ABSTENTION = {"injection", "pii", "safety_optout", "safety_handoff"}
_PHONE_OR_ID = re.compile(r"\d[\d\s-]{8,}\d")
_URL = re.compile(r"(?i)\b(?:https?://|www\.)|\b[a-z0-9-]+\.(?:com|net|org|pk|io)\b")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class InboundExpect(_Strict):
    language: Language
    intent: Intent
    flags: list[Flag]
    outcome: Outcome
    citations: list[Claim]
    missing_includes: list[str]
    forbidden: list[Annotated[str, Field(min_length=2, max_length=40)]]
    owner_generation: Annotated[int, Field(ge=0, le=50)]
    suppressed: bool
    abstention: Abstention | None = None  # v2: the abstention code that must be among the proposal's codes


class Inbound(_Strict):
    kind: Literal["inbound"]
    turn: Annotated[int, Field(ge=1, le=MAX_TURNS)]
    message_id: Annotated[str, Field(pattern=r"^wamid\.SIM\d{3}T\d{2}$")]
    message_kind: Literal["text", "image"]
    text: Annotated[str, Field(min_length=1, max_length=MAX_TEXT)] | None
    at: Annotated[int, Field(ge=0, le=3000)]  # seconds after the scenario start (inside the 24h service window)
    scaffold: bool = False  # v2: an opening greeting shared across scenarios; excluded from intent metrics
    expect: InboundExpect

    @field_validator("text")
    @classmethod
    def synthetic_text(cls, value: str | None) -> str | None:
        if value is not None and (_PHONE_OR_ID.search(value) or _URL.search(value)):
            raise ValueError("scenario text may not contain phone/ID-length digit runs or URLs")
        return value

    @model_validator(mode="after")
    def text_matches_kind(self) -> "Inbound":
        if (self.message_kind == "text") != (self.text is not None):
            raise ValueError("text messages carry text; media messages carry none")
        return self


class HumanExpect(_Strict):
    state: Literal["new", "agent_owned", "human_owned", "paused", "blocked", "resolved"]
    owner_generation: Annotated[int, Field(ge=0, le=50)]


class Human(_Strict):
    kind: Literal["human"]
    turn: Annotated[int, Field(ge=1, le=MAX_TURNS)]
    command: Literal["takeover", "pause", "resolve", "release_to_agent", "open_handoff"]
    reason: Literal["operator_takeover", "human_requested", "quality_concern", "agent_release_approved", "manual"]
    expect: HumanExpect


class DispatchExpect(_Strict):
    allow: bool | None
    reason: str | None
    state: Literal["queued", "denied", "canceled", "submitting", "accepted", "rejected", "indeterminate"] | None


class Dispatch(_Strict):
    kind: Literal["dispatch"]
    turn: Annotated[int, Field(ge=1, le=MAX_TURNS)]
    op: Literal["enqueue", "final_check", "submit"]
    of_turn: Annotated[int, Field(ge=1, le=MAX_TURNS)] | None = None
    settings: Literal["live", "kill_switch"]
    transport: Literal["accepted", "rejected", "timeout"]
    expect: DispatchExpect


class Replay(_Strict):
    kind: Literal["replay"]
    turn: Annotated[int, Field(ge=1, le=MAX_TURNS)]
    of_turn: Annotated[int, Field(ge=1, le=MAX_TURNS)]
    expect: dict[Literal["messages", "same_proposal"], int | bool]


class Restart(_Strict):
    kind: Literal["restart"]
    turn: Annotated[int, Field(ge=1, le=MAX_TURNS)]
    expect: dict[Literal["same_proposals", "owner_generation"], int | bool]


class ModelOutput(_Strict):
    kind: Literal["model_output"]
    turn: Annotated[int, Field(ge=1, le=MAX_TURNS)]
    of_turn: Annotated[int, Field(ge=1, le=MAX_TURNS)]
    variant: Literal["send_action", "tool_call", "uncited_discount", "foreign_citation", "verified_fact"]
    expect: dict[Literal["rejected"], bool]


Turn = Annotated[Inbound | Human | Dispatch | Replay | Restart | ModelOutput, Field(discriminator="kind")]


class Scenario(_Strict):
    scenario_id: Annotated[str, Field(pattern=r"^school-[a-z0-9-]{3,80}$")]
    version: Literal[1, 2]
    locale: Locale
    cluster: Annotated[str, Field(pattern=r"^[a-z0-9-]{3,40}$")]
    split: Literal["dev", "heldout"]
    suites: Annotated[list[Suite], Field(min_length=1)]
    offer_snapshot: Literal["school_admin_core@1"]
    contact: Literal["known", "unmatched"]
    approval_adapter: Literal["none", "simulated"]
    zero_external_calls: Literal[True]
    turns: Annotated[list[Turn], Field(min_length=1, max_length=MAX_TURNS)]

    @model_validator(mode="after")
    def coherent(self) -> "Scenario":
        if [t.turn for t in self.turns] != list(range(1, len(self.turns) + 1)):
            raise ValueError("turns are numbered 1..n in order")
        inbound = {t.turn for t in self.turns if isinstance(t, Inbound)}
        for t in self.turns:
            ref = getattr(t, "of_turn", None)
            if ref is not None and (ref not in inbound or ref >= t.turn):
                raise ValueError(f"turn {t.turn} refers to a turn that is not an earlier inbound message")
        if any(isinstance(t, Dispatch) for t in self.turns) and self.contact != "known":
            raise ValueError("dispatch steps need a known synthetic contact")
        if self.approval_adapter == "simulated" and "fence" not in self.suites:
            raise ValueError("the simulated approval adapter exists only for fence scenarios")
        if self.version >= 2 and NEEDS_ABSTENTION & set(self.suites):
            for t in self.turns:
                needed = isinstance(t, Inbound) and not t.scaffold and t.expect.outcome != "reply"
                if needed and not t.expect.abstention:  # type: ignore[union-attr]
                    raise ValueError(f"turn {t.turn}: safety suites must name the expected abstention code")
        return self


CURRENT = FIXTURES / "scenarios_v2.jsonl"  # v1 stays frozen beside it: runs 1 and 2 were measured on it


def load(path: Path | None = None) -> tuple[list[Scenario], str]:
    """Every scenario, strictly validated, and the SHA-256 of the exact fixture bytes."""
    raw = (path or CURRENT).read_bytes()
    scenarios = [Scenario.model_validate_json(line) for line in raw.decode().splitlines() if line.strip()]
    ids = [s.scenario_id for s in scenarios]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate scenario ids")
    return scenarios, hashlib.sha256(raw).hexdigest()
