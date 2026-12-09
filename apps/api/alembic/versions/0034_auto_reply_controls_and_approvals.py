"""Simulated auto-replies (P6.5, ADR-035): owner-signed controls, reply approval receipts and a text-free outcome trail.

- `auto_reply_controls`: the per-organization control. Append-only; the highest `seq` wins and no row means
  disabled. An enabled row names an intent allowlist, a threshold mode, caps, the pinned classifier and composer
  versions and an expiry of at most 30 days. Opt-out, human-request, abusive and ambiguous intents are impossible.
- `reply_approvals`: approval receipts (human or policy). Append-only; whether a receipt is still valid is computed
  on every read (P4.4 pattern), so a receipt is never edited.
- `auto_reply_outcomes`: what each machine step decided, with fixed codes only: no message text, sender digest or
  phone hint.

`dispatch_attempts`, `reply_proposals` and `reply_proposal_reviews` are unchanged.

Revision ID: 0034
Revises: 0033
Create Date: 2026-12-09
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0034"
down_revision: str | None = "0033"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INTENTS = "ARRAY['interested', 'needs_details', 'request_demo', 'defer', 'objection', 'not_interested']::varchar[]"
OUTCOMES = "'disabled', 'skipped', 'denied', 'accepted', 'rejected', 'indeterminate', 'conflict', 'stranded'"
APPEND_ONLY = ("auto_reply_controls", "reply_approvals", "auto_reply_outcomes")
EMPTY = sa.text("'{}'::varchar[]")


def _fk(cols: list[str], target: str, name: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(["organization_id", *cols], [f"{target}.organization_id", f"{target}.id"], name=name)


def _base(table: str) -> list[sa.Constraint]:
    return [
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{table}")),
        sa.UniqueConstraint("organization_id", "id", name=op.f(f"uq_{table}_organization_id_id")),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"], name=op.f(f"fk_{table}_organization_id_organizations")
        ),
    ]


def upgrade() -> None:
    op.create_table(
        "auto_reply_controls",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("decision", sa.String(16), nullable=False),
        sa.Column("threshold", sa.String(20), nullable=True),
        sa.Column("intents", postgresql.ARRAY(sa.String(20)), server_default=EMPTY, nullable=False),
        sa.Column("max_auto_per_thread_24h", sa.SmallInteger(), nullable=True),
        sa.Column("max_auto_per_org_24h", sa.SmallInteger(), nullable=True),
        sa.Column("classifier_version", sa.String(40), nullable=True),
        sa.Column("composer_version", sa.String(40), nullable=True),
        sa.Column("policy_version", sa.String(40), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("actor_id", sa.Uuid(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("idempotency_key", sa.String(100), nullable=False),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("seq >= 1", name=op.f("ck_auto_reply_controls_seq_positive")),
        sa.CheckConstraint("decision IN ('enabled', 'disabled')", name=op.f("ck_auto_reply_controls_decision")),
        sa.CheckConstraint(
            "threshold IN ('human_each', 'policy_low_risk')", name=op.f("ck_auto_reply_controls_threshold")
        ),
        sa.CheckConstraint(f"intents <@ {INTENTS}", name=op.f("ck_auto_reply_controls_intents_draftable")),
        sa.CheckConstraint("max_auto_per_thread_24h BETWEEN 1 AND 3", name=op.f("ck_auto_reply_controls_thread_cap")),
        sa.CheckConstraint("max_auto_per_org_24h BETWEEN 1 AND 20", name=op.f("ck_auto_reply_controls_org_cap")),
        sa.CheckConstraint(
            "classifier_version ~ '^[a-z0-9.-]{3,40}$'", name=op.f("ck_auto_reply_controls_classifier_version_format")
        ),
        sa.CheckConstraint(
            "policy_version = 'auto-reply-policy-1.0'", name=op.f("ck_auto_reply_controls_policy_version")
        ),
        sa.CheckConstraint("char_length(reason) BETWEEN 3 AND 500", name=op.f("ck_auto_reply_controls_reason_length")),
        sa.CheckConstraint(
            "idempotency_key ~ '^[A-Za-z0-9._:-]{8,100}$'", name=op.f("ck_auto_reply_controls_idempotency_key_format")
        ),
        sa.CheckConstraint(
            "request_digest ~ '^[0-9a-f]{64}$'", name=op.f("ck_auto_reply_controls_request_digest_format")
        ),
        sa.CheckConstraint(
            "decision <> 'enabled' OR (threshold IS NOT NULL AND cardinality(intents) BETWEEN 1 AND 6"
            " AND classifier_version IS NOT NULL AND composer_version IS NOT NULL"
            " AND max_auto_per_thread_24h IS NOT NULL AND max_auto_per_org_24h IS NOT NULL"
            " AND expires_at IS NOT NULL AND expires_at > created_at"
            " AND expires_at <= created_at + interval '30 days')",
            name=op.f("ck_auto_reply_controls_enabled_binding"),
        ),
        sa.CheckConstraint(
            "decision <> 'disabled' OR (threshold IS NULL AND cardinality(intents) = 0 AND expires_at IS NULL"
            " AND max_auto_per_thread_24h IS NULL AND max_auto_per_org_24h IS NULL)",
            name=op.f("ck_auto_reply_controls_disabled_empty"),
        ),
        _fk(["actor_id"], "users", "fk_auto_reply_controls_org_actor"),
        sa.UniqueConstraint("organization_id", "seq", name="uq_auto_reply_controls_seq"),
        sa.UniqueConstraint("organization_id", "idempotency_key", name="uq_auto_reply_controls_idempotency"),
        *_base("auto_reply_controls"),
    )
    op.create_table(
        "reply_approvals",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("proposal_id", sa.Uuid(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("thread_id", sa.Uuid(), nullable=False),
        sa.Column("inbound_message_id", sa.Uuid(), nullable=False),
        sa.Column("control_id", sa.Uuid(), nullable=False),
        sa.Column("intent_observation_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(8), nullable=False),
        sa.Column("content_digest", sa.String(64), nullable=False),
        sa.Column("input_digest", sa.String(64), nullable=False),
        sa.Column("classifier_version", sa.String(40), nullable=False),
        sa.Column("composer_version", sa.String(40), nullable=False),
        sa.Column("owner_generation", sa.Integer(), nullable=False),
        sa.Column("contact_id", sa.Uuid(), nullable=False),
        sa.Column("provider_connection_id", sa.Uuid(), nullable=False),
        sa.Column("reviewer_id", sa.Uuid(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("simulation_only", sa.Boolean(), nullable=False),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("idempotency_key", sa.String(100), nullable=False),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.CheckConstraint("seq >= 1", name=op.f("ck_reply_approvals_seq_positive")),
        sa.CheckConstraint("kind IN ('human', 'policy')", name=op.f("ck_reply_approvals_kind")),
        sa.CheckConstraint("content_digest ~ '^[0-9a-f]{64}$'", name=op.f("ck_reply_approvals_content_digest_format")),
        sa.CheckConstraint("input_digest ~ '^[0-9a-f]{64}$'", name=op.f("ck_reply_approvals_input_digest_format")),
        sa.CheckConstraint("owner_generation >= 0", name=op.f("ck_reply_approvals_owner_generation")),
        sa.CheckConstraint(
            "reason IS NULL OR char_length(reason) BETWEEN 3 AND 500", name=op.f("ck_reply_approvals_reason_length")
        ),
        sa.CheckConstraint("simulation_only", name=op.f("ck_reply_approvals_simulation_only")),
        sa.CheckConstraint(
            "idempotency_key ~ '^[A-Za-z0-9._:-]{8,100}$'", name=op.f("ck_reply_approvals_idempotency_key_format")
        ),
        sa.CheckConstraint("request_digest ~ '^[0-9a-f]{64}$'", name=op.f("ck_reply_approvals_request_digest_format")),
        sa.CheckConstraint(
            "(kind = 'human') = (reviewer_id IS NOT NULL AND reason IS NOT NULL)",
            name=op.f("ck_reply_approvals_human_binding"),
        ),
        sa.CheckConstraint(
            "expires_at > approved_at AND expires_at <= approved_at + interval '24 hours'",
            name=op.f("ck_reply_approvals_expiry"),
        ),
        _fk(["proposal_id"], "reply_proposals", "fk_reply_approvals_org_proposal"),
        _fk(["thread_id"], "inbox_threads", "fk_reply_approvals_org_thread"),
        _fk(["inbound_message_id"], "provider_inbound_messages", "fk_reply_approvals_org_message"),
        _fk(["control_id"], "auto_reply_controls", "fk_reply_approvals_org_control"),
        _fk(["intent_observation_id"], "intent_observations", "fk_reply_approvals_org_observation"),
        _fk(["contact_id"], "contacts", "fk_reply_approvals_org_contact"),
        _fk(["provider_connection_id"], "provider_connections", "fk_reply_approvals_org_connection"),
        _fk(["reviewer_id"], "users", "fk_reply_approvals_org_reviewer"),
        sa.UniqueConstraint("organization_id", "proposal_id", "seq", name="uq_reply_approvals_seq"),
        sa.UniqueConstraint("organization_id", "idempotency_key", name="uq_reply_approvals_idempotency"),
        *_base("reply_approvals"),
    )
    op.create_index("ix_reply_approvals_policy_window", "reply_approvals", ["organization_id", "kind", "approved_at"])
    op.create_table(
        "auto_reply_outcomes",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("proposal_id", sa.Uuid(), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=True),
        sa.Column("approval_id", sa.Uuid(), nullable=True),
        sa.Column("attempt_id", sa.Uuid(), nullable=True),
        sa.Column("control_id", sa.Uuid(), nullable=True),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.Column("codes", postgresql.ARRAY(sa.String(64)), server_default=EMPTY, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(f"outcome IN ({OUTCOMES})", name=op.f("ck_auto_reply_outcomes_outcome")),
        sa.CheckConstraint("cardinality(codes) <= 20", name=op.f("ck_auto_reply_outcomes_codes_bounded")),
        _fk(["proposal_id"], "reply_proposals", "fk_auto_reply_outcomes_org_proposal"),
        _fk(["approval_id"], "reply_approvals", "fk_auto_reply_outcomes_org_approval"),
        _fk(["attempt_id"], "dispatch_attempts", "fk_auto_reply_outcomes_org_attempt"),
        _fk(["control_id"], "auto_reply_controls", "fk_auto_reply_outcomes_org_control"),
        *_base("auto_reply_outcomes"),
    )
    op.create_index(
        "uq_auto_reply_outcomes_job", "auto_reply_outcomes", ["organization_id", "job_id"], unique=True,
        postgresql_where=sa.text("job_id IS NOT NULL"),
    )  # fmt: skip
    for table in APPEND_ONLY:
        op.execute(
            f"CREATE TRIGGER {table}_append_only BEFORE UPDATE OR DELETE ON {table}"
            " FOR EACH ROW EXECUTE FUNCTION hermecious_append_only()"
        )


def downgrade() -> None:
    # Controls, receipts and outcomes are audit evidence: export first on data-bearing databases.
    for table in APPEND_ONLY:
        op.execute(f"DROP TRIGGER {table}_append_only ON {table}")
    op.drop_index("uq_auto_reply_outcomes_job", table_name="auto_reply_outcomes")
    op.drop_table("auto_reply_outcomes")
    op.drop_index("ix_reply_approvals_policy_window", table_name="reply_approvals")
    op.drop_table("reply_approvals")
    op.drop_table("auto_reply_controls")
