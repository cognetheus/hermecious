"""Reply approval, the per-organization control and the kill switch for simulated auto-replies (P6.5, ADR-035).

**Approval replaces `fence.APPROVAL`.** `approved()` is the fence's only approval source. It takes the control's
advisory lock in SHARE mode *inside* `final_check` (after the owner `FOR SHARE` and attempt `FOR UPDATE` locks) and
then re-reads everything, so a disable that committed first always denies, and a disable that starts later waits
until the fence point committed. Every failure is the fence's single reason `reply_not_approved`; the detailed codes
appear in approve 409s, `auto_reply_outcomes` and the reply-proposal views.

**Receipts are append-only.** Whether one still approves its draft is computed on every read (P4.4 pattern): a
receipt bound to an older control, owner generation, content or input digest, or past its expiry is simply stale.
A re-enable never revives an old receipt, and revocation needs no new decision: reject the draft, disable the
control, or change ownership.

**What approval is not:** permission to send. The fence still checks eligibility, the kill switch, the live gate and
the connection, and in this release the only transport is `SimulationTransport` (zero egress).

**Who may do what:** starting is owner-only (an interactive session, the deployment flag on); stopping is open to any
owner or operator with an interactive session, even with the flag off. A human approval needs a second person
(four-eyes). Machine receipts (`kind='policy'`) are written by the job only, and never under a person's name in
`action_audits`.
"""

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from sqlalchemy import func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.accounts import management
from app.accounts import service as account_service
from app.accounts.models import Account
from app.auth.dependencies import Capability
from app.auth.models import User
from app.auth.service import Actor
from app.autoreply import policy
from app.autoreply.models import AutoReplyControl, ReplyApproval
from app.contacts.models import Contact
from app.conversations import fence
from app.conversations.models import ConversationOwner, DispatchAttempt
from app.core.clock import Clock
from app.core.errors import Conflict, Forbidden, NotFound, Unprocessable
from app.core.settings import Settings
from app.evaluation import service as evaluation
from app.inbox.models import InboxThread
from app.intent import classifier
from app.intent import service as intent
from app.intent.models import IntentObservationRow, IntentReview
from app.jobs.models import TERMINAL, Job
from app.jobs.service import enqueue_job
from app.replies import composer
from app.replies import service as replies
from app.replies.models import ReplyProposalRow
from app.whatsapp import content
from app.whatsapp.models import ProviderInboundMessage

CONTROL_LOCK = "auto_reply_control:"  # advisory key prefix; pattern from discovery/runner.py
CAP_LOCK = "auto_reply_cap:"
POLICY_RECEIPT_TTL = timedelta(minutes=15)
HUMAN_RECEIPT_TTL = timedelta(hours=24)
JOB_TYPE = "conversation.auto_reply"
ATTEMPT_KEY_PREFIX = "auto_reply."  # every P6.5 dispatch attempt key starts with this
# A stale receipt can be replaced by a new human approval; any other code blocks approval.
RECEIPT_CODES = frozenset(
    {"control_changed", "approval_expired", "owner_generation_changed", "content_changed", "threshold_requires_human"}
)
NOTICE = "Simulation only: nothing is sent to WhatsApp."


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def lock_control(db: Session, org: uuid.UUID, *, shared: bool) -> None:
    """The control's advisory lock for this transaction: SHARE in the fence, EXCLUSIVE while the control changes."""
    function = "pg_advisory_xact_lock_shared" if shared else "pg_advisory_xact_lock"
    db.execute(text(f"SELECT {function}(hashtextextended(:key, 0))"), {"key": f"{CONTROL_LOCK}{org}"})


def latest_control(db: Session, org: uuid.UUID) -> AutoReplyControl | None:
    """A fresh read of the newest control row (no row means disabled)."""
    return db.scalar(
        select(AutoReplyControl)
        .where(AutoReplyControl.organization_id == org)
        .order_by(AutoReplyControl.seq.desc())
        .limit(1)
    )


def _usable(control: AutoReplyControl | None, now: datetime) -> bool:
    return (
        control is not None and control.decision == "enabled" and control.expires_at is not None
        and now < control.expires_at and control.classifier_version == classifier.CLASSIFIER_VERSION
        and control.composer_version == composer.COMPOSER_VERSION
    )  # fmt: skip


def content_digest(proposal: ReplyProposalRow) -> str:
    """sha256 of the canonical stored `reply.v1` payload: what a human approves is exactly what would be sent."""
    return hashlib.sha256(
        json.dumps(proposal.proposal_json, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _latest_receipt(db: Session, org: uuid.UUID, proposal_id: uuid.UUID) -> ReplyApproval | None:
    return db.scalar(
        select(ReplyApproval)
        .where(ReplyApproval.organization_id == org, ReplyApproval.proposal_id == proposal_id)
        .order_by(ReplyApproval.seq.desc())
        .limit(1)
    )


def prior_attempt(db: Session, org: uuid.UUID, proposal: ReplyProposalRow) -> str | None:
    """Why this draft may not be approved or attempted again, or None. One inbound message gets at most one
    dispatch attempt (any state, any key), whichever of its drafts it was for: `draft_already_attempted` for this
    draft, `inbound_already_attempted` for another draft of the same inbound (a regenerated draft with changed
    inputs, e.g. another offer, is a new row; it must not answer the same message twice)."""
    own = db.scalar(
        select(DispatchAttempt.id)
        .where(DispatchAttempt.organization_id == org, DispatchAttempt.reply_proposal_id == proposal.id)
        .limit(1)
    )
    if own is not None:
        return "draft_already_attempted"
    return "inbound_already_attempted" if _sibling_attempted(db, org, proposal) else None


def _sibling_attempted(db: Session, org: uuid.UUID, proposal: ReplyProposalRow) -> bool:
    """Does any dispatch attempt (any state) exist for another draft of this draft's inbound message?"""
    siblings = select(ReplyProposalRow.id).where(
        ReplyProposalRow.organization_id == org,
        ReplyProposalRow.inbound_message_id == proposal.inbound_message_id,
        ReplyProposalRow.id != proposal.id,
    )
    found = db.scalar(
        select(DispatchAttempt.id)
        .where(DispatchAttempt.organization_id == org, DispatchAttempt.reply_proposal_id.in_(siblings))
        .limit(1)
    )
    return found is not None


def _inbound(db: Session, org: uuid.UUID, message_id: uuid.UUID) -> ProviderInboundMessage | None:
    return db.scalar(
        select(ProviderInboundMessage).where(
            ProviderInboundMessage.organization_id == org, ProviderInboundMessage.id == message_id
        )
    )


def facts(
    db: Session, org: uuid.UUID, proposal: ReplyProposalRow, control: AutoReplyControl, settings: Settings,
    now: datetime, inbound: ProviderInboundMessage,
) -> policy.Facts:  # fmt: skip
    """What the low-risk predicate reads. Lineage and intent come from the same reads the inbox uses; never text."""
    message_id = proposal.inbound_message_id
    lineage = replies.views(db, org, [message_id], content.keyring(settings), now).get(message_id, [])
    entry = next((e for e in lineage if e["id"] == str(proposal.id)), None)
    observation = None
    if proposal.intent_observation_id is not None:
        observation = db.scalar(
            select(IntentObservationRow).where(
                IntentObservationRow.organization_id == org,
                IntentObservationRow.id == proposal.intent_observation_id,
            )
        )
    current = intent.views(db, org, [message_id]).get(message_id)  # no texts: evidence is never read here
    review = None
    if observation is not None:
        review = db.scalar(
            select(IntentReview)
            .where(IntentReview.organization_id == org, IntentReview.observation_id == observation.id)
            .order_by(IntentReview.reviewed_at.desc(), IntentReview.id.desc())
            .limit(1)
        )
    fixture = False
    if inbound.contact_id is not None:
        account = db.scalar(
            select(Account)
            .join(Contact, (Contact.account_id == Account.id) & (Contact.organization_id == Account.organization_id))
            .where(Contact.organization_id == org, Contact.id == inbound.contact_id)
        )
        fixture = account is not None and evaluation.fixture_only(db, org, account)
    p = proposal.proposal_json
    result: dict[str, Any] = observation.result_json if observation is not None else {}
    return policy.Facts(
        proposal_status=proposal.status, recommended_action=proposal.recommended_action,
        abstention_codes=tuple(p.get("abstention_codes") or ()), escalate=bool(p.get("escalate", True)),
        proposal_intent=str(p.get("intent")), composer_version=proposal.composer_version,
        is_latest=bool(lineage) and lineage[0]["id"] == str(proposal.id),
        stale=entry is None or bool(entry["stale"]), rejected=entry is None or entry["rejected"] is not None,
        observation_id=str(observation.id) if observation is not None else None,
        current_observation_id=current["observation_id"] if current else None,
        classifier_version=observation.classifier_version if observation is not None else None,
        requires_human_review=observation.requires_human_review if observation is not None else None,
        confidence=result.get("confidence"), safety_flags=tuple(result.get("safety_flags") or ()),
        secondary_intents=tuple(result.get("secondary_intents") or ()),
        primary_intent=observation.primary_intent if observation is not None else None,
        latest_review_decision=review.decision if review is not None else None,
        contact_matched=inbound.contact_id is not None, fixture_only=fixture,
        control_intents=tuple(control.intents), control_classifier_version=control.classifier_version or "",
        control_composer_version=control.composer_version or "",
        code_classifier_version=classifier.CLASSIFIER_VERSION, code_composer_version=composer.COMPOSER_VERSION,
    )  # fmt: skip


@dataclass(frozen=True)
class Status:
    state: Literal["approved", "not_approved"]
    codes: list[str]
    approval: ReplyApproval | None
    control: AutoReplyControl | None


def status(
    db: Session, org: uuid.UUID, proposal: ReplyProposalRow, *, owner: ConversationOwner | None,
    attempt: DispatchAttempt | None, settings: Settings, now: datetime,
) -> Status:  # fmt: skip
    """Whether this draft is approved right now, with every reason it is not, in a fixed order (ADR-035 §7).

    `settings` is re-checked here because `model_copy` skips validators. The low-risk facts are read only when the
    deployment flag is on and an enabled control exists (they are bound to the control's allowlist)."""
    codes: list[str] = []
    if settings.auto_replies != "simulation":
        codes.append("auto_replies_off")
    if settings.reply_proposals != "fixtures":
        codes.append("real_inbound_blocked")
    flags_ok = not codes
    control = latest_control(db, org)
    if control is None or control.decision != "enabled":
        codes.append("control_disabled")
    else:
        if control.expires_at is None or now >= control.expires_at:
            codes.append("control_expired")
        if (control.classifier_version, control.composer_version) != (
            classifier.CLASSIFIER_VERSION, composer.COMPOSER_VERSION,
        ):  # fmt: skip
            codes.append("policy_version_changed")
    inbound = _inbound(db, org, proposal.inbound_message_id)
    if inbound is None:  # fail closed: without the drafted message nothing can be bound or judged low-risk
        codes.append("inbound_missing")
    if flags_ok and control is not None and control.decision == "enabled" and inbound is not None:
        codes += policy.low_risk(facts(db, org, proposal, control, settings, now, inbound))
    if _sibling_attempted(db, org, proposal):  # one attempt per inbound message: also denies at final_check
        codes.append("inbound_already_attempted")
    receipt = _latest_receipt(db, org, proposal.id)
    if receipt is None:
        codes.append("approval_missing")
    else:
        if control is None or receipt.control_id != control.id:
            codes.append("control_changed")  # a re-enable never revives an old receipt
        if now >= receipt.expires_at:
            codes.append("approval_expired")
        if owner is None or receipt.owner_generation != owner.owner_generation:
            codes.append("owner_generation_changed")
        if receipt.content_digest != content_digest(proposal) or receipt.input_digest != proposal.input_digest:
            codes.append("content_changed")
        if receipt.kind == "policy" and (control is None or control.threshold != "policy_low_risk"):
            codes.append("threshold_requires_human")
    if attempt is not None and (
        inbound is None or attempt.purpose != "service_reply" or attempt.reply_proposal_id != proposal.id
        or attempt.contact_id != inbound.contact_id or attempt.provider_connection_id != inbound.provider_connection_id
        or (receipt is not None and (attempt.contact_id != receipt.contact_id
                                     or attempt.provider_connection_id != receipt.provider_connection_id))
    ):  # fmt: skip
        codes.append("binding_mismatch")
    return Status("approved" if not codes else "not_approved", codes, receipt, control)


def approved(query: fence.ApprovalQuery) -> bool:
    """`fence.APPROVAL`: lock the control (SHARE) first, then decide from fresh reads."""
    lock_control(query.db, query.org, shared=True)
    found = status(query.db, query.org, query.proposal, owner=query.owner, attempt=query.attempt,
                   settings=query.settings, now=query.now)  # fmt: skip
    return found.state == "approved"


def mode(db: Session, org: uuid.UUID, settings: Settings, now: datetime) -> Literal["disabled", "simulation_only"]:
    """What the ownership view shows: `simulation_only` only while the flag is on and a usable control exists."""
    if settings.auto_replies != "simulation" or settings.reply_proposals != "fixtures":
        return "disabled"
    return "simulation_only" if _usable(latest_control(db, org), now) else "disabled"


# --- the control (owner-signed, append-only) ------------------------------------------------------------------------


def cancel_queued(db: Session, org: uuid.UUID, now: datetime) -> int:
    """Disable, second transaction: queued P6.5 attempts are cancelled. Submitted ones are left as they are."""
    result = db.execute(
        update(DispatchAttempt)
        .where(DispatchAttempt.organization_id == org, DispatchAttempt.state == "queued",
               DispatchAttempt.idempotency_key.startswith(ATTEMPT_KEY_PREFIX, autoescape=True))
        .values(state="canceled", deny_reason="auto_reply_disabled", updated_at=now,
                version=DispatchAttempt.version + 1)
        .execution_options(synchronize_session=False)
    )  # fmt: skip
    return int(getattr(result, "rowcount", 0) or 0)


def _clean_reason(reason: str) -> str:
    note = " ".join(reason.split())[:500]
    if len(note) < 3:
        raise Unprocessable("REASON_REQUIRED: give a reason of 3 to 500 characters")
    return note


def set_control(
    db: Session, *, actor: Actor, clock: Clock, settings: Settings, command: Literal["enable", "disable"],
    threshold: str | None, intents: list[str], max_auto_per_thread_24h: int | None, max_auto_per_org_24h: int | None,
    expires_in_days: int | None, expected_seq: int, reason: str, idempotency_key: str,
) -> tuple[AutoReplyControl, bool, int]:  # fmt: skip
    """Enable (owner only) or disable (owner or operator) auto-replies for the organization. (row, created, canceled).

    Two transactions on purpose: the first holds only the control's EXCLUSIVE advisory lock (a `final_check` holds
    owner SHARE, then attempt UPDATE, then waits on the control SHARE, so holding both here could deadlock); the
    second cancels queued P6.5 attempts. A crash in between leaves them queued, and the fence still denies them."""
    if command == "enable":
        account_service._require(actor, Capability.ADMINISTER)  # starting is owner-only
    else:
        account_service._require(actor, Capability.MUTATE)  # stopping is open to owners and operators
    if not actor.verifier:  # system, job, classifier or model actors have no interactive session
        raise Forbidden()
    if command == "enable" and settings.auto_replies != "simulation":
        raise Conflict("auto_replies_off")
    if command not in ("enable", "disable"):
        raise Unprocessable("UNKNOWN_COMMAND")
    note = _clean_reason(reason)
    if command == "enable":
        if threshold not in ("human_each", "policy_low_risk"):
            raise Unprocessable("THRESHOLD_INVALID")
        if not intents or len(set(intents)) != len(intents) or not set(intents) <= set(policy.DRAFTABLE_INTENTS):
            raise Unprocessable("INTENTS_INVALID: choose one or more distinct draftable intents")
        if max_auto_per_thread_24h is None or not 1 <= max_auto_per_thread_24h <= 3:
            raise Unprocessable("CAP_INVALID")
        if max_auto_per_org_24h is None or not 1 <= max_auto_per_org_24h <= 20:
            raise Unprocessable("CAP_INVALID")
        if expires_in_days is None or not 1 <= expires_in_days <= 30:
            raise Unprocessable("EXPIRY_INVALID: a control expires within 1 to 30 days")
    else:  # a disable row carries nothing else (a DB CHECK pins it)
        threshold, intents, max_auto_per_thread_24h, max_auto_per_org_24h, expires_in_days = None, [], None, None, None
    bound = {"threshold": threshold, "intents": list(intents), "thread": max_auto_per_thread_24h,
             "org": max_auto_per_org_24h, "days": expires_in_days}  # fmt: skip
    org, now = actor.organization_id, clock.now()
    request = _digest({"command": command, **bound, "expected_seq": expected_seq, "reason": note})
    lock_control(db, org, shared=False)
    prior = db.scalar(select(AutoReplyControl).where(AutoReplyControl.organization_id == org,
                                                     AutoReplyControl.idempotency_key == idempotency_key))  # fmt: skip
    if prior is not None:
        db.rollback()
        if prior.request_digest != request:
            raise Conflict("idempotency_key was already used for a different request")
        return prior, False, 0
    latest = latest_control(db, org)
    if expected_seq != (latest.seq if latest is not None else 0):
        db.rollback()
        raise Conflict("control_changed: the auto-reply control changed; reload and retry")
    enable = command == "enable"
    row = AutoReplyControl(
        organization_id=org, seq=(latest.seq if latest is not None else 0) + 1,
        decision="enabled" if enable else "disabled", threshold=threshold, intents=list(intents),
        max_auto_per_thread_24h=max_auto_per_thread_24h, max_auto_per_org_24h=max_auto_per_org_24h,
        classifier_version=classifier.CLASSIFIER_VERSION if enable else None,
        composer_version=composer.COMPOSER_VERSION if enable else None, policy_version=policy.POLICY_VERSION,
        expires_at=now + timedelta(days=expires_in_days) if expires_in_days is not None else None,
        actor_id=actor.user_id, reason=note, idempotency_key=idempotency_key, request_digest=request, created_at=now,
    )  # fmt: skip
    db.add(row)
    db.flush()
    management._audit(db, actor, clock, f"auto_reply.{row.decision}", row.id,
                      {"seq": row.seq, "threshold": row.threshold, "intents": list(row.intents),
                       "expires_at": row.expires_at.isoformat() if row.expires_at else None},
                      target_type="auto_reply_control")  # fmt: skip
    try:
        db.commit()  # releases the EXCLUSIVE lock: any later final_check reads this row
    except IntegrityError:
        db.rollback()
        raise Conflict("control_changed: the auto-reply control changed; reload and retry") from None
    canceled = 0
    if not enable:
        canceled = cancel_queued(db, org, now)
        db.commit()
    return row, True, canceled


# --- human approval -------------------------------------------------------------------------------------------------


def _receipt_by_key(db: Session, org: uuid.UUID, key: str) -> ReplyApproval | None:
    return db.scalar(select(ReplyApproval).where(ReplyApproval.organization_id == org,
                                                 ReplyApproval.idempotency_key == key))  # fmt: skip


def _next_seq(db: Session, org: uuid.UUID, proposal_id: uuid.UUID) -> int:
    return int(db.scalar(select(func.coalesce(func.max(ReplyApproval.seq), 0)).where(
        ReplyApproval.organization_id == org, ReplyApproval.proposal_id == proposal_id)) or 0) + 1  # fmt: skip


def approve(
    db: Session, *, actor: Actor, clock: Clock, settings: Settings, message_id: uuid.UUID, proposal_id: uuid.UUID,
    expected_digest: str, expected_owner_generation: int, reason: str, idempotency_key: str,
) -> tuple[ReplyApproval, bool]:  # fmt: skip
    """A second person approves exactly this draft content for this owner generation (simulation only).

    Returns (receipt, created). Approval enqueues the `conversation.auto_reply` job in the same transaction."""
    account_service._require(actor, Capability.MUTATE)
    if not actor.verifier:
        raise Forbidden()
    if settings.auto_replies != "simulation":
        raise Conflict("auto_replies_off")
    org, now = actor.organization_id, clock.now()
    proposal = db.scalar(
        select(ReplyProposalRow).where(
            ReplyProposalRow.organization_id == org, ReplyProposalRow.id == proposal_id,
            ReplyProposalRow.inbound_message_id == message_id,
        )
    )  # fmt: skip
    inbound = _inbound(db, org, message_id)
    if proposal is None or inbound is None:
        raise NotFound()
    note = _clean_reason(reason)
    request = _digest({"message": str(message_id), "proposal": str(proposal_id), "content": expected_digest,
                       "generation": expected_owner_generation, "reason": note})  # fmt: skip
    thread = replies._thread(db, inbound, lock=True)  # serializes approvals of this conversation
    prior = _receipt_by_key(db, org, idempotency_key)
    if prior is not None:
        db.rollback()
        if prior.request_digest != request or prior.proposal_id != proposal_id:
            raise Conflict("idempotency_key was already used for a different request")
        return prior, False
    if thread is None or thread.id != proposal.thread_id:
        db.rollback()
        raise Conflict("reply_not_current")
    if actor.user_id == proposal.requested_by:  # four-eyes (owner decision, conservative default)
        db.rollback()
        raise Forbidden("four_eyes_required: the person who requested the draft cannot approve it")
    owner = db.scalar(select(ConversationOwner).where(ConversationOwner.organization_id == org,
                                                      ConversationOwner.thread_id == proposal.thread_id))  # fmt: skip
    if owner is None or owner.state != "agent_owned" or owner.owner_type != "agent":
        db.rollback()
        raise Conflict("conversation_not_agent_owned")
    if owner.owner_generation != expected_owner_generation:
        db.rollback()
        raise Conflict("owner_generation_changed")
    if expected_digest != content_digest(proposal):
        db.rollback()
        raise Conflict("content_changed")
    if (attempted := prior_attempt(db, org, proposal)) is not None:  # one attempt per inbound message, ever
        db.rollback()
        raise Conflict(attempted)
    found = status(db, org, proposal, owner=owner, attempt=None, settings=settings, now=now)
    blocking = [c for c in found.codes if c not in RECEIPT_CODES and c != "approval_missing"]
    if blocking:
        db.rollback()
        raise Conflict(blocking[0])
    if not found.codes and _job_pending(db, org, proposal.id):
        db.rollback()
        raise Conflict("already_approved")
    # A valid receipt whose job ended without any attempt (e.g. the worker died before `fence.enqueue`; the job is
    # never retried) may be re-approved: a new seq enqueues a new job. The fixed per-draft attempt key still allows
    # at most one attempt, even if the old job were somehow still running.
    control = found.control
    assert control is not None and inbound.contact_id is not None  # noqa: S101  # status() checked both
    assert proposal.intent_observation_id is not None  # noqa: S101
    seq = _next_seq(db, org, proposal.id)
    row = ReplyApproval(
        organization_id=org, proposal_id=proposal.id, seq=seq, thread_id=proposal.thread_id,
        inbound_message_id=inbound.id, control_id=control.id, intent_observation_id=proposal.intent_observation_id,
        kind="human", content_digest=expected_digest, input_digest=proposal.input_digest,
        classifier_version=control.classifier_version or "", composer_version=control.composer_version or "",
        owner_generation=owner.owner_generation, contact_id=inbound.contact_id,
        provider_connection_id=inbound.provider_connection_id, reviewer_id=actor.user_id, reason=note,
        simulation_only=True, approved_at=now, expires_at=now + HUMAN_RECEIPT_TTL, idempotency_key=idempotency_key,
        request_digest=request,
    )  # fmt: skip
    db.add(row)
    db.flush()
    management._audit(db, actor, clock, "reply.approved", proposal.id,
                      {"seq": seq, "kind": "human", "control_seq": control.seq,
                       "generation": owner.owner_generation, "simulation_only": True},
                      target_type="reply_proposal")  # fmt: skip
    enqueue_job(db, organization_id=org, environment=settings.environment, job_type=JOB_TYPE, schema_version=1,
                payload={"proposal_id": str(proposal.id)}, idempotency_key=f"auto_reply.{proposal.id}.approval-{seq}",
                clock=clock)  # fmt: skip
    try:
        db.commit()
    except IntegrityError:  # the same key committed concurrently
        db.rollback()
        prior = _receipt_by_key(db, org, idempotency_key)
        if prior is None or prior.request_digest != request:
            raise Conflict("idempotency_key was already used for a different request") from None
        return prior, False
    return row, True


# --- policy approval (machine receipts) -----------------------------------------------------------------------------


def _job_pending(db: Session, org: uuid.UUID, proposal_id: uuid.UUID) -> bool:
    """Is a `conversation.auto_reply` job for this draft still pending, waiting to retry or running?"""
    found = db.scalar(
        select(Job.id)
        .where(Job.organization_id == org, Job.job_type == JOB_TYPE,
               Job.payload_json["proposal_id"].astext == str(proposal_id),
               Job.status.not_in([s.value for s in TERMINAL]))
        .limit(1)
    )  # fmt: skip
    return found is not None


def grant_policy(
    db: Session, org: uuid.UUID, proposal: ReplyProposalRow, owner: ConversationOwner, settings: Settings,
    now: datetime,
) -> ReplyApproval | list[str]:  # fmt: skip
    """The job's policy receipt for a low-risk draft under a `policy_low_risk` control, or the codes why not.

    One transaction: control SHARE lock, the organization's EXCLUSIVE cap lock (so the 24h caps are linearized),
    the thread row lock, a fresh status, the caps, then the receipt. Not written to `action_audits`: the receipt
    (`kind='policy'`, `control_id`) is the record."""
    generation = owner.owner_generation
    proposal_id, thread_id = proposal.id, proposal.thread_id
    lock_control(db, org, shared=True)
    db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": f"{CAP_LOCK}{org}"})
    db.scalar(select(InboxThread.id).where(InboxThread.organization_id == org, InboxThread.id == thread_id)
              .with_for_update())  # fmt: skip
    fresh = db.scalar(select(ConversationOwner).where(ConversationOwner.organization_id == org,
                                                      ConversationOwner.thread_id == thread_id)
                      .execution_options(populate_existing=True))  # fmt: skip
    if fresh is None or fresh.state != "agent_owned" or fresh.owner_type != "agent":
        db.rollback()
        return ["conversation_not_agent_owned"]
    if fresh.owner_generation != generation:
        db.rollback()
        return ["owner_generation_changed"]
    found = status(db, org, proposal, owner=fresh, attempt=None, settings=settings, now=now)
    control = found.control
    if found.codes != ["approval_missing"] or control is None or control.threshold != "policy_low_risk":
        db.rollback()
        # No codes: a valid receipt committed since the caller's unlocked read (e.g. a concurrent human approval,
        # whose own job dispatches). Its codes are the truth; never invent `threshold_requires_human`.
        return found.codes or ["already_approved"]
    since = now - timedelta(hours=24)
    window = (
        select(func.count())
        .select_from(ReplyApproval)
        .where(ReplyApproval.organization_id == org, ReplyApproval.kind == "policy", ReplyApproval.approved_at > since)
    )
    capped: list[str] = []
    if int(db.scalar(window.where(ReplyApproval.thread_id == thread_id)) or 0) >= (
        control.max_auto_per_thread_24h or 0
    ):
        capped.append("cap_thread")
    if int(db.scalar(window) or 0) >= (control.max_auto_per_org_24h or 0):
        capped.append("cap_org")
    if capped:
        db.rollback()
        return capped
    inbound = _inbound(db, org, proposal.inbound_message_id)
    assert inbound is not None and inbound.contact_id is not None  # noqa: S101  # status() checked both
    assert proposal.intent_observation_id is not None  # noqa: S101
    digest = content_digest(proposal)
    key = f"auto_reply.policy.{proposal_id}.{control.seq}.g{generation}"
    row = ReplyApproval(
        organization_id=org, proposal_id=proposal_id, seq=_next_seq(db, org, proposal_id), thread_id=thread_id,
        inbound_message_id=inbound.id, control_id=control.id, intent_observation_id=proposal.intent_observation_id,
        kind="policy", content_digest=digest, input_digest=proposal.input_digest,
        classifier_version=control.classifier_version or "", composer_version=control.composer_version or "",
        owner_generation=generation, contact_id=inbound.contact_id,
        provider_connection_id=inbound.provider_connection_id, reviewer_id=None, reason=None, simulation_only=True,
        approved_at=now, expires_at=now + POLICY_RECEIPT_TTL, idempotency_key=key,
        request_digest=_digest({"proposal": str(proposal_id), "control": str(control.id), "generation": generation,
                                "content": digest}),
    )  # fmt: skip
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return ["policy_receipt_exists"]
    return row


def on_proposed(db: Session, row: ReplyProposalRow, settings: Settings, clock: Clock) -> None:
    """Called inside P6.2 `generate()` for a new draft, before its commit. Enqueues the job only when the flag is on
    and an enabled, unexpired `policy_low_risk` control exists; otherwise (the default) it does nothing. Drafts
    created before the control was enabled are never auto-handled (fail closed)."""
    if settings.auto_replies != "simulation" or settings.reply_proposals != "fixtures" or row.status != "proposed":
        return
    control = latest_control(db, row.organization_id)
    if not _usable(control, clock.now()) or control is None or control.threshold != "policy_low_risk":
        return
    enqueue_job(db, organization_id=row.organization_id, environment=settings.environment, job_type=JOB_TYPE,
                schema_version=1, payload={"proposal_id": str(row.id)}, idempotency_key=f"auto_reply.{row.id}.proposed",
                clock=clock)  # fmt: skip


# --- reads ----------------------------------------------------------------------------------------------------------


def annotate(
    db: Session, org: uuid.UUID, lineage: dict[uuid.UUID, list[dict[str, Any]]], settings: Settings, now: datetime
) -> dict[uuid.UUID, list[dict[str, Any]]]:
    """Additive: each reply-proposal view entry gains `content_digest` and `approval` {state, codes, kind,
    expires_at}. `sent: False` and the "DRAFT — NOT SENT" label are unchanged."""
    ids = [uuid.UUID(e["id"]) for entries in lineage.values() for e in entries]
    if not ids:
        return lineage
    rows = {r.id: r for r in db.scalars(select(ReplyProposalRow).where(ReplyProposalRow.organization_id == org,
                                                                       ReplyProposalRow.id.in_(ids)))}  # fmt: skip
    owners = {
        o.thread_id: o for o in db.scalars(select(ConversationOwner).where(
            ConversationOwner.organization_id == org,
            ConversationOwner.thread_id.in_({r.thread_id for r in rows.values()})))
    }  # fmt: skip
    for entries in lineage.values():
        for entry in entries:
            row = rows.get(uuid.UUID(entry["id"]))
            if row is None:
                continue
            found = status(db, org, row, owner=owners.get(row.thread_id), attempt=None, settings=settings, now=now)
            entry["content_digest"] = content_digest(row)
            entry["approval"] = {
                "state": found.state, "codes": found.codes,
                "kind": found.approval.kind if found.approval else None,
                "expires_at": found.approval.expires_at.isoformat() if found.approval else None,
                "simulation_only": True,
            }  # fmt: skip
    return lineage


def _control_view(row: AutoReplyControl, users: dict[uuid.UUID, str]) -> dict[str, Any]:
    return {
        "seq": row.seq, "decision": row.decision, "threshold": row.threshold, "intents": list(row.intents),
        "caps": {"per_thread_24h": row.max_auto_per_thread_24h, "per_org_24h": row.max_auto_per_org_24h},
        "classifier_version": row.classifier_version, "composer_version": row.composer_version,
        "policy_version": row.policy_version, "expires_at": row.expires_at.isoformat() if row.expires_at else None,
        "actor": users.get(row.actor_id), "at": row.created_at.isoformat(), "reason": row.reason,
    }  # fmt: skip


def view(db: Session, org: uuid.UUID, settings: Settings, now: datetime) -> dict[str, Any]:
    """`GET /auto-replies`: the flag, the effective state, why it is not active, the control and its history."""
    rows = list(db.scalars(select(AutoReplyControl).where(AutoReplyControl.organization_id == org)
                           .order_by(AutoReplyControl.seq.desc()).limit(50)))  # fmt: skip
    latest = rows[0] if rows else None
    users = {u.id: (u.display_name or u.email_canonical.split("@")[0])
             for u in db.scalars(select(User).where(User.organization_id == org))}  # fmt: skip
    codes: list[str] = []
    if settings.auto_replies != "simulation":
        codes.append("auto_replies_off")
    if settings.reply_proposals != "fixtures":
        codes.append("real_inbound_blocked")
    if latest is None or latest.decision != "enabled":
        codes.append("control_disabled")
    else:
        if latest.expires_at is None or now >= latest.expires_at:
            codes.append("control_expired")
        if (latest.classifier_version, latest.composer_version) != (
            classifier.CLASSIFIER_VERSION, composer.COMPOSER_VERSION,
        ):  # fmt: skip
            codes.append("policy_version_changed")
    return {
        "flag": settings.auto_replies, "state": "simulation_only" if not codes else "disabled", "codes": codes,
        "control": _control_view(latest, users) if latest is not None else None,
        "history": [_control_view(r, users) for r in rows],
        "current_versions": {"classifier": classifier.CLASSIFIER_VERSION, "composer": composer.COMPOSER_VERSION,
                             "policy": policy.POLICY_VERSION},
        "notice": NOTICE, "simulation_only": True,
    }  # fmt: skip
