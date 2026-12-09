"""Simulated auto-reply controls, approval receipts and outcomes (P6.5, ADR-035). All three are append-only.

- `AutoReplyControl`: the owner-signed per-organization control. The highest `seq` wins; no row means disabled.
- `ReplyApproval`: a human or policy approval receipt for one reply draft. Its validity is computed on every read
  (P4.4 pattern), never stored: a receipt bound to an older control, owner generation or content is simply stale.
- `AutoReplyOutcome`: what one machine step decided, as fixed codes. Never message text, a sender digest or a hint.
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from app.persistence.base import Base

DRAFTABLE = "ARRAY['interested', 'needs_details', 'request_demo', 'defer', 'objection', 'not_interested']::varchar[]"
OUTCOMES = ("disabled", "skipped", "denied", "accepted", "rejected", "indeterminate", "conflict", "stranded")
EMPTY = text("'{}'::varchar[]")


def _org_fk(cols: list[str], target: str, name: str) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(["organization_id", *cols], [f"{target}.organization_id", f"{target}.id"], name=name)


class AutoReplyControl(Base):
    __tablename__ = "auto_reply_controls"
    __table_args__ = (
        UniqueConstraint("organization_id", "id"),
        UniqueConstraint("organization_id", "seq", name="uq_auto_reply_controls_seq"),
        UniqueConstraint("organization_id", "idempotency_key", name="uq_auto_reply_controls_idempotency"),
        _org_fk(["actor_id"], "users", "fk_auto_reply_controls_org_actor"),
        CheckConstraint("seq >= 1", name="seq_positive"),
        CheckConstraint("decision IN ('enabled', 'disabled')", name="decision"),
        CheckConstraint("threshold IN ('human_each', 'policy_low_risk')", name="threshold"),
        CheckConstraint(f"intents <@ {DRAFTABLE}", name="intents_draftable"),
        CheckConstraint("max_auto_per_thread_24h BETWEEN 1 AND 3", name="thread_cap"),
        CheckConstraint("max_auto_per_org_24h BETWEEN 1 AND 20", name="org_cap"),
        CheckConstraint("classifier_version ~ '^[a-z0-9.-]{3,40}$'", name="classifier_version_format"),
        CheckConstraint("policy_version = 'auto-reply-policy-1.0'", name="policy_version"),
        CheckConstraint("char_length(reason) BETWEEN 3 AND 500", name="reason_length"),
        CheckConstraint("idempotency_key ~ '^[A-Za-z0-9._:-]{8,100}$'", name="idempotency_key_format"),
        CheckConstraint("request_digest ~ '^[0-9a-f]{64}$'", name="request_digest_format"),
        CheckConstraint(
            "decision <> 'enabled' OR (threshold IS NOT NULL AND cardinality(intents) BETWEEN 1 AND 6"
            " AND classifier_version IS NOT NULL AND composer_version IS NOT NULL"
            " AND max_auto_per_thread_24h IS NOT NULL AND max_auto_per_org_24h IS NOT NULL"
            " AND expires_at IS NOT NULL AND expires_at > created_at"
            " AND expires_at <= created_at + interval '30 days')",
            name="enabled_binding",
        ),
        CheckConstraint(
            "decision <> 'disabled' OR (threshold IS NULL AND cardinality(intents) = 0 AND expires_at IS NULL"
            " AND max_auto_per_thread_24h IS NULL AND max_auto_per_org_24h IS NULL)",
            name="disabled_empty",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id"))
    seq: Mapped[int] = mapped_column(Integer)
    decision: Mapped[str] = mapped_column(String(16))
    threshold: Mapped[str | None] = mapped_column(String(20))
    intents: Mapped[list[str]] = mapped_column(ARRAY(String(20)), server_default=EMPTY)
    max_auto_per_thread_24h: Mapped[int | None] = mapped_column(SmallInteger)
    max_auto_per_org_24h: Mapped[int | None] = mapped_column(SmallInteger)
    classifier_version: Mapped[str | None] = mapped_column(String(40))
    composer_version: Mapped[str | None] = mapped_column(String(40))
    policy_version: Mapped[str] = mapped_column(String(40))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    actor_id: Mapped[uuid.UUID]
    reason: Mapped[str] = mapped_column(Text)
    idempotency_key: Mapped[str] = mapped_column(String(100))
    request_digest: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ReplyApproval(Base):
    __tablename__ = "reply_approvals"
    __table_args__ = (
        UniqueConstraint("organization_id", "id"),
        UniqueConstraint("organization_id", "proposal_id", "seq", name="uq_reply_approvals_seq"),
        UniqueConstraint("organization_id", "idempotency_key", name="uq_reply_approvals_idempotency"),
        _org_fk(["proposal_id"], "reply_proposals", "fk_reply_approvals_org_proposal"),
        _org_fk(["thread_id"], "inbox_threads", "fk_reply_approvals_org_thread"),
        _org_fk(["inbound_message_id"], "provider_inbound_messages", "fk_reply_approvals_org_message"),
        _org_fk(["control_id"], "auto_reply_controls", "fk_reply_approvals_org_control"),
        _org_fk(["intent_observation_id"], "intent_observations", "fk_reply_approvals_org_observation"),
        _org_fk(["contact_id"], "contacts", "fk_reply_approvals_org_contact"),
        _org_fk(["provider_connection_id"], "provider_connections", "fk_reply_approvals_org_connection"),
        _org_fk(["reviewer_id"], "users", "fk_reply_approvals_org_reviewer"),
        CheckConstraint("seq >= 1", name="seq_positive"),
        CheckConstraint("kind IN ('human', 'policy')", name="kind"),
        CheckConstraint("content_digest ~ '^[0-9a-f]{64}$'", name="content_digest_format"),
        CheckConstraint("input_digest ~ '^[0-9a-f]{64}$'", name="input_digest_format"),
        CheckConstraint("owner_generation >= 0", name="owner_generation"),
        CheckConstraint("reason IS NULL OR char_length(reason) BETWEEN 3 AND 500", name="reason_length"),
        CheckConstraint("simulation_only", name="simulation_only"),
        CheckConstraint("idempotency_key ~ '^[A-Za-z0-9._:-]{8,100}$'", name="idempotency_key_format"),
        CheckConstraint("request_digest ~ '^[0-9a-f]{64}$'", name="request_digest_format"),
        CheckConstraint("(kind = 'human') = (reviewer_id IS NOT NULL AND reason IS NOT NULL)", name="human_binding"),
        CheckConstraint("expires_at > approved_at AND expires_at <= approved_at + interval '24 hours'", name="expiry"),
        Index("ix_reply_approvals_policy_window", "organization_id", "kind", "approved_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id"))
    proposal_id: Mapped[uuid.UUID]
    seq: Mapped[int] = mapped_column(Integer)
    thread_id: Mapped[uuid.UUID]
    inbound_message_id: Mapped[uuid.UUID]
    control_id: Mapped[uuid.UUID]
    intent_observation_id: Mapped[uuid.UUID]
    kind: Mapped[str] = mapped_column(String(8))
    content_digest: Mapped[str] = mapped_column(String(64))
    input_digest: Mapped[str] = mapped_column(String(64))
    classifier_version: Mapped[str] = mapped_column(String(40))
    composer_version: Mapped[str] = mapped_column(String(40))
    owner_generation: Mapped[int] = mapped_column(Integer)
    contact_id: Mapped[uuid.UUID]
    provider_connection_id: Mapped[uuid.UUID]
    reviewer_id: Mapped[uuid.UUID | None]
    reason: Mapped[str | None] = mapped_column(Text)
    simulation_only: Mapped[bool] = mapped_column(Boolean)
    approved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    idempotency_key: Mapped[str] = mapped_column(String(100))
    request_digest: Mapped[str] = mapped_column(String(64))


class AutoReplyOutcome(Base):
    __tablename__ = "auto_reply_outcomes"
    __table_args__ = (
        UniqueConstraint("organization_id", "id"),
        _org_fk(["proposal_id"], "reply_proposals", "fk_auto_reply_outcomes_org_proposal"),
        _org_fk(["approval_id"], "reply_approvals", "fk_auto_reply_outcomes_org_approval"),
        _org_fk(["attempt_id"], "dispatch_attempts", "fk_auto_reply_outcomes_org_attempt"),
        _org_fk(["control_id"], "auto_reply_controls", "fk_auto_reply_outcomes_org_control"),
        CheckConstraint(f"outcome IN ({', '.join(repr(o) for o in OUTCOMES)})", name="outcome"),
        CheckConstraint("cardinality(codes) <= 20", name="codes_bounded"),
        Index(
            "uq_auto_reply_outcomes_job",
            "organization_id",
            "job_id",
            unique=True,
            postgresql_where=text("job_id IS NOT NULL"),
        ),  # fmt: skip
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id"))
    proposal_id: Mapped[uuid.UUID]
    job_id: Mapped[uuid.UUID | None]
    approval_id: Mapped[uuid.UUID | None]
    attempt_id: Mapped[uuid.UUID | None]
    control_id: Mapped[uuid.UUID | None]
    outcome: Mapped[str] = mapped_column(String(16))
    codes: Mapped[list[str]] = mapped_column(ARRAY(String(64)), server_default=EMPTY)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
