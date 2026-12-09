"""Read-only WhatsApp inbox projection (P5.4, ADR-029).

A thread is one external party on one provider connection, keyed by the sender's keyed digest. It holds only
ordering and review state; messages and statuses stay in the signed P5.2/P5.3 source tables and are read from there.
Both writers (the P5.2 processor and the P5.3 test send) and the rebuild only move values forward (`greatest`), so
redelivery, racing workers and repeated rebuilds converge on the same row.

`InboxPosition` records the order in which each inbound message entered its thread (1, 2, 3, ... per party),
assigned under the thread row lock. `last_inbound_seq` and `reviewed_through_seq` are positions in that order, so a
message projected after a review is always unread, even if P5.2 received it earlier (a parked and re-queued item).
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.persistence.base import Base


class InboxThread(Base):
    __tablename__ = "inbox_threads"
    __table_args__ = (
        UniqueConstraint("organization_id", "id"),
        UniqueConstraint("provider_connection_id", "party_key_id", "party_digest", name="uq_inbox_threads_party"),
        ForeignKeyConstraint(
            ["organization_id", "provider_connection_id"],
            ["provider_connections.organization_id", "provider_connections.id"],
            name="fk_inbox_threads_org_connection",
        ),
        CheckConstraint("party_digest ~ '^[0-9a-f]{64}$'", name="party_digest_format"),
        CheckConstraint("reviewed_through_seq <= last_inbound_seq", name="reviewed_not_ahead"),
        ForeignKeyConstraint(
            ["organization_id", "reviewed_by"],
            ["users.organization_id", "users.id"],
            name="fk_inbox_threads_org_reviewer",
        ),
        Index("ix_inbox_threads_activity", "organization_id", "last_activity_at", "id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id"))
    provider_connection_id: Mapped[uuid.UUID]
    party_key_id: Mapped[str] = mapped_column(String(16))
    party_digest: Mapped[str] = mapped_column(String(64))
    party_hint: Mapped[str] = mapped_column(String(40))
    last_activity_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_inbound_seq: Mapped[int] = mapped_column(BigInteger)  # position of the newest inbound message, 0 if none
    reviewed_through_seq: Mapped[int] = mapped_column(BigInteger)
    reviewed_by: Mapped[uuid.UUID | None]
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    version: Mapped[int] = mapped_column(Integer)


class InboxPosition(Base):
    """The position of one verified inbound message in its thread, in projection order (never reassigned)."""

    __tablename__ = "inbox_positions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["organization_id", "message_id"],
            ["provider_inbound_messages.organization_id", "provider_inbound_messages.id"],
            name="fk_inbox_positions_org_message",
        ),
        CheckConstraint("seq >= 1", name="seq_positive"),
    )

    message_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id"))
    seq: Mapped[int] = mapped_column(BigInteger)
