"""The `conversation.auto_reply` job (P6.5, ADR-035): approve-or-skip one draft, then pass it through the dispatch
fence with the zero-egress simulation transport. Never retried (`max_attempts=1`), never in production.

Steps: flag → draft → no earlier attempt for this draft or any other draft of its inbound message (any state) →
matched contact → agent owner → approval (an
existing valid receipt, or a policy receipt under `policy_low_risk`) → `fence.enqueue` (one fixed key per draft) →
`fence.final_check` → only on allow, immediately, `fence.submit`. Every step ends in one text-free
`auto_reply_outcomes` row; a replayed job writes nothing new (unique per job).

The job is not atomic (the fence commits internally). Safety rests on the fixed per-draft attempt key, the
any-attempt pre-check, `max_attempts=1` and terminal `Conflict` handling. A crash between the fence point and the
submit claim leaves a `submitting` attempt: a live state, so the draft is blocked for good (fail closed).
"""

import re
import uuid
from collections.abc import Callable
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.autoreply import service
from app.autoreply.models import AutoReplyOutcome
from app.autoreply.transport import DisabledTransport, SimulationTransport
from app.conversations import fence
from app.conversations.models import ConversationOwner, DispatchAttempt
from app.core.errors import Conflict
from app.core.settings import Settings, load_settings
from app.jobs.registry import JobContext
from app.replies.models import ReplyProposalRow
from app.whatsapp.models import ProviderInboundMessage

_CODE = re.compile(r"^[a-z0-9_:]{2,64}$")


def _record(
    db: Session, org: uuid.UUID, proposal_id: uuid.UUID, job_id: uuid.UUID | None, outcome: str, codes: list[str],
    *, now: datetime, approval_id: uuid.UUID | None = None, attempt_id: uuid.UUID | None = None,
    control_id: uuid.UUID | None = None,
) -> dict[str, Any]:  # fmt: skip
    """One outcome row per job, committed. Codes are fixed identifiers only; anything else is replaced."""
    clean = [c if _CODE.fullmatch(c) else "unrecognized_code" for c in (c[:64] for c in codes)][:20]
    db.execute(
        insert(AutoReplyOutcome)
        .values(id=uuid.uuid4(), organization_id=org, proposal_id=proposal_id, job_id=job_id, approval_id=approval_id,
                attempt_id=attempt_id, control_id=control_id, outcome=outcome, codes=clean, created_at=now)
        .on_conflict_do_nothing(index_elements=["organization_id", "job_id"],
                                index_where=AutoReplyOutcome.job_id.isnot(None))
    )  # fmt: skip
    db.commit()
    return {"outcome": outcome, "codes": clean}


def run(
    db: Session, *, org: uuid.UUID, proposal_id: uuid.UUID, job_id: uuid.UUID | None, settings: Settings,
    fence_settings: Callable[[Settings], Settings], transport: fence.Transport, now: datetime,
) -> dict[str, Any]:  # fmt: skip
    proposal = db.scalar(select(ReplyProposalRow).where(ReplyProposalRow.organization_id == org,
                                                        ReplyProposalRow.id == proposal_id))  # fmt: skip
    if proposal is None:  # another organization's id, or none at all: nothing is written
        db.rollback()
        return {"outcome": "not_found", "codes": []}
    thread_id, message_id = proposal.thread_id, proposal.inbound_message_id

    def record(outcome: str, codes: list[str], **ids: uuid.UUID | None) -> dict[str, Any]:
        db.rollback()  # end any read transaction; the outcome commits on its own
        return _record(db, org, proposal_id, job_id, outcome, codes, now=now, **ids)

    if settings.auto_replies != "simulation":
        return record("disabled", ["auto_replies_off"])
    # A draft is never enqueued twice (even after a takeover and a re-release), and an inbound message is never
    # answered twice (a regenerated draft of the same message is a new row with a new id).
    if (attempted := service.prior_attempt(db, org, proposal)) is not None:
        return record("skipped", [attempted])
    inbound = db.scalar(select(ProviderInboundMessage).where(ProviderInboundMessage.organization_id == org,
                                                             ProviderInboundMessage.id == message_id))  # fmt: skip
    if inbound is None or inbound.contact_id is None:
        return record("skipped", ["unmatched_contact"])
    contact_id, connection_id = inbound.contact_id, inbound.provider_connection_id
    owner = db.scalar(select(ConversationOwner).where(ConversationOwner.organization_id == org,
                                                      ConversationOwner.thread_id == thread_id))  # fmt: skip
    if owner is None or owner.state != "agent_owned" or owner.owner_type != "agent":  # never ensure()d here
        return record("skipped", ["conversation_not_agent_owned"])
    generation = owner.owner_generation
    found = service.status(db, org, proposal, owner=owner, attempt=None, settings=settings, now=now)
    control_id = found.control.id if found.control is not None else None
    if found.state == "approved" and found.approval is not None:
        approval_id = found.approval.id
    elif (found.codes == ["approval_missing"] and found.control is not None
          and found.control.threshold == "policy_low_risk"):  # fmt: skip
        granted = service.grant_policy(db, org, proposal, owner, settings, now)
        if isinstance(granted, list):
            return record("skipped", granted, control_id=control_id)
        approval_id = granted.id
    else:
        return record("skipped", found.codes, control_id=control_id)
    ids: dict[str, uuid.UUID | None] = {"approval_id": approval_id, "control_id": control_id}
    try:
        attempt = fence.enqueue(
            db, org=org, thread_id=thread_id, reply_proposal_id=proposal_id, contact_id=contact_id,
            connection_id=connection_id, purpose="service_reply", trace_id=f"auto_reply:{job_id}",
            idempotency_key=f"{service.ATTEMPT_KEY_PREFIX}{proposal_id}", now=now,
        )  # fmt: skip
    except Conflict:
        return record("conflict", ["attempt_key_conflict"], **ids)
    attempt_id, attempt_state = attempt.id, attempt.state
    ids["attempt_id"] = attempt_id
    if attempt_state != "queued":
        return record("skipped", [f"attempt_{attempt_state}"], **ids)
    decision = fence.final_check(db, org=org, attempt_id=attempt_id, expected_generation=generation,
                                 settings=fence_settings(settings), now=now)  # fmt: skip
    if not decision.allow:
        return record("denied", decision.reasons, **ids)
    try:  # immediately after allow, with no other I/O in between
        outcome = fence.submit(db, org=org, attempt_id=attempt_id, transport=transport, now=now)
    except Conflict:  # another runner won the claim: terminal, never re-raised
        return record("conflict", ["submit_claim_lost"], **ids)
    except Exception:
        db.rollback()
        state = db.scalar(select(DispatchAttempt.state).where(DispatchAttempt.id == attempt_id))
        _record(db, org, proposal_id, job_id, "stranded" if state == "submitting" else "indeterminate",
                [f"attempt_{state}"], now=now, **ids)  # fmt: skip
        raise  # the job goes to dead (max_attempts=1); the attempt is never resubmitted
    return record(outcome if outcome in ("accepted", "rejected") else "indeterminate", [], **ids)


def _validated(settings: Settings) -> Settings:
    return settings


def handle(
    db: Session, ctx: JobContext, payload: Any, *, load: Callable[[], Settings] = load_settings,
    fence_settings: Callable[[Settings], Settings] = _validated,
    transport_factory: Callable[[Settings], fence.Transport] = SimulationTransport,
) -> dict[str, Any]:  # fmt: skip
    """The job handler. Settings are loaded and validated per job; the transport is built from them, never from the
    copy handed to the fence. With the flag off no transport is built at all: `run` records `disabled` first (a
    worker restarted with the flag off and a provider WhatsApp mode must still leave that record, not die in the
    transport's constructor guard)."""
    settings = load()
    built: fence.Transport = (
        transport_factory(settings) if settings.auto_replies == "simulation" else DisabledTransport()
    )
    return run(db, org=ctx.organization_id, proposal_id=payload.proposal_id, job_id=ctx.job_id, settings=settings,
               fence_settings=fence_settings, transport=built, now=ctx.now)  # fmt: skip
