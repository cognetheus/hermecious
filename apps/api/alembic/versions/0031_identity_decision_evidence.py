"""Identity decisions record the evidence the reviewer decided on (audit finding F063, Batch 04 P2.3).

Additive and nullable: decisions recorded before this revision keep NULL (their evidence was not captured and is
not reconstructed). The append-only trigger on `identity_decisions` is untouched; adding columns is not an UPDATE.

Revision ID: 0031
Revises: 0030
Create Date: 2026-12-09
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0031"
down_revision: str | None = "0030"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("identity_decisions", sa.Column("evidence_source_record_ids", postgresql.JSONB(), nullable=True))
    op.add_column("identity_decisions", sa.Column("evidence_json", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("identity_decisions", "evidence_json")
    op.drop_column("identity_decisions", "evidence_source_record_ids")
