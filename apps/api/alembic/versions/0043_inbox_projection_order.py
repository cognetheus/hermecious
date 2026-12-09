"""Inbox projection order and an org-scoped reviewer (P5.4 audit findings F169, F172).

- `inbox_positions`: the order in which each verified inbound message entered its thread, assigned under the thread
  row lock. Unread and review state compare against this order instead of the P5.2 arrival order, so a message that
  is projected late (parked and re-queued, or held by a killed worker) after a later message was already reviewed is
  still unread. Existing messages are numbered per party in arrival order, and existing thread values are mapped
  onto the new numbering (a thread reviewed through arrival N is reviewed through the last position at or before N).
- `inbox_threads.reviewed_by` now references `users` through `(organization_id, id)`, so a review can never name a
  user of another organization.
- `readiness_attestations.kind` also accepts `meta_app_permissions` (P5.5 audit finding F181, RELEASE-01
  "identity/permissions"). The downgrade fails loudly if such an attestation exists: attestations are evidence.

Revision ID: 0043
Revises: 0029
Create Date: 2026-12-09
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0043"
down_revision: str | None = "0029"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_KINDS = "'meta_business_verification', 'pakistan_legal_review', 'real_test_receipt', 'operations_readiness'"
NEW_KINDS = OLD_KINDS + ", 'meta_app_permissions'"


def upgrade() -> None:
    op.create_table(
        "inbox_positions",
        sa.Column("message_id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("seq", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("seq >= 1", name=op.f("ck_inbox_positions_seq_positive")),
        sa.ForeignKeyConstraint(
            ["organization_id", "message_id"],
            ["provider_inbound_messages.organization_id", "provider_inbound_messages.id"],
            name="fk_inbox_positions_org_message",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"], name=op.f("fk_inbox_positions_organization_id_organizations")
        ),
        sa.PrimaryKeyConstraint("message_id", name=op.f("pk_inbox_positions")),
    )
    op.execute(
        "INSERT INTO inbox_positions (message_id, organization_id, seq)"
        " SELECT m.id, m.organization_id, row_number() OVER ("
        "   PARTITION BY m.provider_connection_id, m.sender_key_id, m.sender_digest ORDER BY i.arrival_seq, m.id)"
        " FROM provider_inbound_messages m JOIN provider_event_items i ON i.id = m.event_item_id"
    )
    # One statement: the subqueries read the old (arrival-order) values of the row being updated.
    op.execute(
        "UPDATE inbox_threads t SET"
        " reviewed_through_seq = COALESCE((SELECT max(p.seq) FROM provider_inbound_messages m"
        "   JOIN provider_event_items i ON i.id = m.event_item_id JOIN inbox_positions p ON p.message_id = m.id"
        "   WHERE m.provider_connection_id = t.provider_connection_id AND m.sender_key_id = t.party_key_id"
        "   AND m.sender_digest = t.party_digest AND i.arrival_seq <= t.reviewed_through_seq), 0),"
        " last_inbound_seq = COALESCE((SELECT max(p.seq) FROM provider_inbound_messages m"
        "   JOIN inbox_positions p ON p.message_id = m.id"
        "   WHERE m.provider_connection_id = t.provider_connection_id AND m.sender_key_id = t.party_key_id"
        "   AND m.sender_digest = t.party_digest), 0)"
    )
    op.drop_constraint("fk_inbox_threads_reviewed_by_users", "inbox_threads", type_="foreignkey")
    op.create_foreign_key(
        "fk_inbox_threads_org_reviewer", "inbox_threads", "users", ["organization_id", "reviewed_by"],
        ["organization_id", "id"],
    )  # fmt: skip
    op.drop_constraint(op.f("ck_readiness_attestations_kind"), "readiness_attestations", type_="check")
    op.create_check_constraint(
        op.f("ck_readiness_attestations_kind"), "readiness_attestations", f"kind IN ({NEW_KINDS})"
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_readiness_attestations_kind"), "readiness_attestations", type_="check")
    op.create_check_constraint(
        op.f("ck_readiness_attestations_kind"), "readiness_attestations", f"kind IN ({OLD_KINDS})"
    )
    op.drop_constraint("fk_inbox_threads_org_reviewer", "inbox_threads", type_="foreignkey")
    op.create_foreign_key("fk_inbox_threads_reviewed_by_users", "inbox_threads", "users", ["reviewed_by"], ["id"])
    op.execute(
        "UPDATE inbox_threads t SET"
        " reviewed_through_seq = COALESCE((SELECT max(i.arrival_seq) FROM provider_inbound_messages m"
        "   JOIN provider_event_items i ON i.id = m.event_item_id JOIN inbox_positions p ON p.message_id = m.id"
        "   WHERE m.provider_connection_id = t.provider_connection_id AND m.sender_key_id = t.party_key_id"
        "   AND m.sender_digest = t.party_digest AND p.seq <= t.reviewed_through_seq), 0),"
        " last_inbound_seq = COALESCE((SELECT max(i.arrival_seq) FROM provider_inbound_messages m"
        "   JOIN provider_event_items i ON i.id = m.event_item_id"
        "   WHERE m.provider_connection_id = t.provider_connection_id AND m.sender_key_id = t.party_key_id"
        "   AND m.sender_digest = t.party_digest), 0)"
    )
    op.drop_table("inbox_positions")
