"""The final-dispatch fence (P6.3, ADR-033): the only gate a future automated reply (P6.5) may pass through.

There is no real send path. An attempt's transport is `simulation` (a database check), and P6.3 provides no
transport implementation at all; tests inject a fake one.

**Submission.** `submit` claims the attempt by moving it from `submitting` to `indeterminate` in its own commit
*before* calling the transport (write-ahead unknown, 1.2): a concurrent or crash-retried `submit` finds nothing to
claim, and a crash mid-call leaves the attempt indeterminate, never resubmittable.

**Linearization.** `final_check` locks the conversation owner row `FOR SHARE` (a concurrent takeover takes
`FOR UPDATE`), re-checks everything authoritatively, and either denies or marks the attempt `submitting` before
any network call:
- if a takeover commits first, the generation no longer matches (or the queued attempt was already cancelled by the
  takeover), so the attempt is **denied** before submission;
- if the final check commits first, the attempt was **submitted before the takeover**. It cannot be recalled, and is
  shown as such. A timeout after submission is `indeterminate` and is never retried automatically.

**Checks, in order:**
- the attempt is still queued;
- the owner is the agent;
- the owner generation equals the expected one and the one it was queued under;
- the reply proposal is this conversation's current, unrejected draft;
- no other attempt for the same draft is submitting or was already submitted (1.2: one send per draft, backed by
  the partial unique index `uq_dispatch_attempts_live_draft`);
- no newer inbound message exists in the conversation (1.1, a P6.4 finding), whether already processed or still
  waiting in the P5.2 inbox (1.2), and the draft's sender key is still the current contact key (1.2: after a
  rotation the same person's later messages can no longer be matched, so the draft is refused);
- the reply has a P4.4-style approval (1.3, P6.5: `APPROVAL` receives an `ApprovalQuery`; its default is the real
  `app.autoreply.service.approved`, which denies unless the deployment flag, an owner-enabled control, the fixed
  low-risk predicate and a valid receipt all hold; ADR-035);
- P4.3 eligibility for the contact and purpose (suppression, consent, service window, template, accountable human);
- the global kill switch;
- the P5.5 live gate;
- the connection.
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from sqlalchemy import or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.contacts import service as contacts
from app.conversations.models import ConversationOwner, DispatchAttempt
from app.core.errors import Conflict, DependencyUnavailable, NotFound
from app.core.settings import Settings
from app.eligibility import service as eligibility
from app.release import service as release
from app.replies import service as replies
from app.replies.models import ReplyProposalReview, ReplyProposalRow
from app.whatsapp import content
from app.whatsapp.models import ProviderConnection, ProviderEventItem, ProviderInboundMessage

# 1.1 (P6.4 finding): deny when a newer inbound exists. 1.2 (P6.4 review): one live attempt per draft, unprocessed
# and rotated-key inbound, and submit claims the attempt before the transport call. 1.3 (P6.5): APPROVAL receives an
# ApprovalQuery; real default (ADR-035).
FENCE_VERSION = "dispatch-fence-1.3"
LIVE_STATES = ("submitting", "accepted", "indeterminate")  # a draft in any of these may be at the provider


@dataclass(frozen=True)
class Decision:
    allow: bool
    reasons: list[str] = field(default_factory=list)
    owner_generation: int | None = None


class Transport(Protocol):
    """A send. P6.3 has no implementation; tests inject a fake one. It returns accepted|rejected, or raises
    `TimeoutError` when the outcome is unknown."""

    def submit(self, attempt_id: uuid.UUID) -> str: ...


@dataclass(frozen=True)
class ApprovalQuery:
    """Everything the approval source may read. `final_check` already holds the owner `FOR SHARE` and the attempt
    `FOR UPDATE`; the approval source takes its own locks after them, inside the same transaction."""

    db: Session
    org: uuid.UUID
    proposal: ReplyProposalRow
    attempt: DispatchAttempt
    owner: ConversationOwner
    settings: Settings
    now: datetime


def _reply_approval(query: ApprovalQuery) -> bool:
    from app.autoreply import service as autoreply  # noqa: PLC0415  # avoids an import cycle

    return autoreply.approved(query)


# The approval source (P6.5, ADR-035). Tests may substitute a labelled fake to exercise the rest of the fence; it is
# called with one positional argument.
APPROVAL: Callable[[ApprovalQuery], bool] = _reply_approval


def enqueue(
    db: Session, *, org: uuid.UUID, thread_id: uuid.UUID, reply_proposal_id: uuid.UUID, contact_id: uuid.UUID,
    connection_id: uuid.UUID, purpose: str, trace_id: str, idempotency_key: str, now: datetime,
) -> DispatchAttempt:  # fmt: skip
    """Queue an attempt under the current owner generation (idempotent per key). Queuing is not permission.

    Reusing a key for a different thread, draft, contact, connection or purpose is refused (409), never answered
    with the earlier attempt."""
    owner = db.scalar(
        select(ConversationOwner).where(
            ConversationOwner.organization_id == org, ConversationOwner.thread_id == thread_id
        )
    )
    if owner is None:
        raise NotFound()
    db.execute(
        insert(DispatchAttempt)
        .values(id=uuid.uuid4(), organization_id=org, thread_id=thread_id, reply_proposal_id=reply_proposal_id,
                contact_id=contact_id, provider_connection_id=connection_id, purpose=purpose,
                owner_generation=owner.owner_generation, transport="simulation", state="queued", deny_reason=None,
                trace_id=trace_id, idempotency_key=idempotency_key, created_at=now, updated_at=now, version=1)
        .on_conflict_do_nothing(constraint="uq_dispatch_attempts_idempotency")
    )  # fmt: skip
    db.commit()
    row = db.scalar(select(DispatchAttempt).where(DispatchAttempt.organization_id == org,
                                                  DispatchAttempt.idempotency_key == idempotency_key))  # fmt: skip
    assert row is not None  # noqa: S101
    requested = (thread_id, reply_proposal_id, contact_id, connection_id, purpose)
    if (row.thread_id, row.reply_proposal_id, row.contact_id, row.provider_connection_id, row.purpose) != requested:
        raise Conflict("idempotency_key was already used for a different dispatch attempt")
    return row


def final_check(
    db: Session, *, org: uuid.UUID, attempt_id: uuid.UUID, expected_generation: int, settings: Settings, now: datetime
) -> Decision:
    """Authoritative re-check immediately before submission. On allow, the attempt is `submitting` (committed)."""
    owner_lock = select(ConversationOwner).where(ConversationOwner.organization_id == org)
    attempt = db.scalar(select(DispatchAttempt).where(DispatchAttempt.organization_id == org,
                                                      DispatchAttempt.id == attempt_id))  # fmt: skip
    if attempt is None:
        raise NotFound()
    owner = db.scalar(owner_lock.where(ConversationOwner.thread_id == attempt.thread_id).with_for_update(read=True)
                      .execution_options(populate_existing=True))  # fmt: skip
    attempt = db.scalar(select(DispatchAttempt).where(DispatchAttempt.id == attempt_id).with_for_update()
                        .execution_options(populate_existing=True))  # fmt: skip
    assert owner is not None and attempt is not None  # noqa: S101
    reasons = _reasons(db, org, owner, attempt, expected_generation, settings, now)
    if reasons:
        if attempt.state == "queued":
            attempt.state, attempt.deny_reason = "denied", reasons[0][:64]
            attempt.updated_at, attempt.version = now, attempt.version + 1
        db.commit()
        return Decision(False, reasons, owner.owner_generation)
    attempt.state, attempt.updated_at, attempt.version = "submitting", now, attempt.version + 1
    try:
        db.commit()  # the fence point: from here the attempt may already be at the provider
    except IntegrityError:  # a concurrent final check let another attempt for the same draft through first
        db.rollback()
        db.execute(
            update(DispatchAttempt)
            .where(DispatchAttempt.id == attempt_id, DispatchAttempt.state == "queued")
            .values(state="denied", deny_reason="draft_already_dispatched", updated_at=now,
                    version=DispatchAttempt.version + 1)
        )  # fmt: skip
        db.commit()
        return Decision(False, ["draft_already_dispatched"], owner.owner_generation)
    return Decision(True, [], owner.owner_generation)


def _reasons(
    db: Session, org: uuid.UUID, owner: ConversationOwner, attempt: DispatchAttempt, expected: int,
    settings: Settings, now: datetime,
) -> list[str]:  # fmt: skip
    if attempt.state != "queued":
        return [f"attempt_{attempt.state}"]
    if owner.state != "agent_owned" or owner.owner_type != "agent":
        return [f"owner_{owner.state}"]
    if owner.owner_generation != expected or attempt.owner_generation != expected:
        return ["owner_generation_mismatch"]
    proposal = db.scalar(select(ReplyProposalRow).where(ReplyProposalRow.organization_id == org,
                                                        ReplyProposalRow.id == attempt.reply_proposal_id))  # fmt: skip
    if proposal is None or proposal.thread_id != attempt.thread_id or proposal.status != "proposed":
        return ["reply_not_current"]
    lineage = replies.views(db, org, [proposal.inbound_message_id], content.keyring(settings), now)
    latest = lineage.get(proposal.inbound_message_id, [{}])[0]
    rejected = db.scalar(select(ReplyProposalReview.id).where(ReplyProposalReview.proposal_id == proposal.id))
    if latest.get("id") != str(proposal.id) or latest.get("stale") or rejected is not None:
        return ["reply_not_current"]
    dispatched = db.scalar(
        select(DispatchAttempt.id).where(
            DispatchAttempt.organization_id == org, DispatchAttempt.reply_proposal_id == proposal.id,
            DispatchAttempt.id != attempt.id, DispatchAttempt.state.in_(LIVE_STATES),
        ).limit(1)
    )  # fmt: skip
    if dispatched is not None:  # one send per draft: never a second copy, never a resubmission of an unknown one
        return ["draft_already_dispatched"]
    if (later := _newer_inbound(db, org, proposal.inbound_message_id, settings)) is not None:
        return [later]  # e.g. an opt-out after the drafted question (P6.4)
    if not APPROVAL(ApprovalQuery(db, org, proposal, attempt, owner, settings, now)):
        return ["reply_not_approved"]
    reasons: list[str] = []
    decision: dict[str, Any] = eligibility.decide(
        db, org=org, now=now, settings=settings, contact_id=attempt.contact_id, purpose=attempt.purpose,  # type: ignore[arg-type]
        campaign_id=None, template_ref=None, inbound_ref=None,
    )  # fmt: skip
    if decision["decision"] != "allow_for_simulation":
        reasons += [f"eligibility_{r['code']}" for r in decision["reasons"]] or [f"eligibility_{decision['decision']}"]
    if settings.outreach_kill_switch:
        reasons.append("kill_switch_engaged")
    if (gate := release.live_gate(settings)) is not None:
        reasons.append(f"live_gate_{gate}")
    connection = db.scalar(select(ProviderConnection).where(ProviderConnection.id == attempt.provider_connection_id))
    if connection is None or not connection.enabled or connection.organization_id != org:
        reasons.append("connection_unavailable")
    return reasons


def _newer_inbound(db: Session, org: uuid.UUID, message_id: uuid.UUID, settings: Settings) -> str | None:
    """Did the correspondent write again (by arrival order or provider time) after the drafted message?

    Looks at processed messages and at incoming items still waiting in the P5.2 inbox (paused, lagging, parked as
    failed or quarantined): an opt-out that has not been processed yet must still stop the older draft. Returns the
    deny reason, or None."""
    drafted = db.execute(
        select(ProviderInboundMessage, ProviderEventItem.arrival_seq)
        .join(ProviderEventItem, ProviderEventItem.id == ProviderInboundMessage.event_item_id)
        .where(ProviderInboundMessage.organization_id == org, ProviderInboundMessage.id == message_id)
    ).first()
    if drafted is None:
        return "newer_inbound_message"
    m, seq = drafted
    try:
        current_key = contacts.keyring(settings).current[0]
    except DependencyUnavailable:
        return "sender_key_unavailable"
    if m.sender_key_id != current_key:
        return "sender_key_rotated"  # later messages from this person carry another digest and cannot be matched
    newer = db.scalar(
        select(ProviderInboundMessage.id)
        .join(ProviderEventItem, ProviderEventItem.id == ProviderInboundMessage.event_item_id)
        .where(
            ProviderInboundMessage.organization_id == org, ProviderInboundMessage.id != m.id,
            ProviderInboundMessage.provider_connection_id == m.provider_connection_id,
            ProviderInboundMessage.sender_key_id == m.sender_key_id,
            ProviderInboundMessage.sender_digest == m.sender_digest,
            or_(ProviderEventItem.arrival_seq > seq, ProviderInboundMessage.provider_timestamp > m.provider_timestamp),
        )
        .limit(1)
    )  # fmt: skip
    if newer is not None:
        return "newer_inbound_message"
    sender = ProviderEventItem.normalized_json
    waiting = db.scalar(
        select(ProviderEventItem.id)
        .where(
            ProviderEventItem.organization_id == org,
            ProviderEventItem.provider_connection_id == m.provider_connection_id,
            ProviderEventItem.item_type == "incoming_message",
            ProviderEventItem.processing_status.in_(("pending", "failed", "quarantined")),
            ProviderEventItem.arrival_seq > seq,
            or_(  # the same sender, or a sender that cannot be told apart (fail closed)
                (sender["sender_key_id"].astext == m.sender_key_id)
                & (sender["sender_digest"].astext == m.sender_digest),
                sender["sender_digest"].astext.is_(None),
            ),
        )
        .limit(1)
    )  # fmt: skip
    return "newer_inbound_unprocessed" if waiting is not None else None


def submit(db: Session, *, org: uuid.UUID, attempt_id: uuid.UUID, transport: Transport, now: datetime) -> str:
    """Submit an attempt that passed the fence, exactly once. Unknown outcomes are never retried.

    The attempt is claimed first (`submitting` -> `indeterminate`, committed): only one caller can win the claim,
    and a crash during the transport call leaves it indeterminate rather than resubmittable."""
    claimed = db.execute(
        update(DispatchAttempt)
        .where(DispatchAttempt.organization_id == org, DispatchAttempt.id == attempt_id,
               DispatchAttempt.state == "submitting")
        .values(state="indeterminate", updated_at=now, version=DispatchAttempt.version + 1)
        .execution_options(synchronize_session=False)
    )  # fmt: skip
    db.commit()
    if int(getattr(claimed, "rowcount", 0) or 0) != 1:
        raise Conflict("only an attempt that passed the final check can be submitted, and only once")
    try:
        outcome = transport.submit(attempt_id)
    except TimeoutError:
        outcome = "indeterminate"
    attempt = db.scalar(select(DispatchAttempt).where(DispatchAttempt.id == attempt_id).with_for_update()
                        .execution_options(populate_existing=True))  # fmt: skip
    assert attempt is not None and attempt.state == "indeterminate"  # noqa: S101  # we hold the claim
    attempt.state = outcome if outcome in ("accepted", "rejected", "indeterminate") else "indeterminate"
    attempt.updated_at, attempt.version = now, attempt.version + 1
    db.commit()
    return attempt.state
