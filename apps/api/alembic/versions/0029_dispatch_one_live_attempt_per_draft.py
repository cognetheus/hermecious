"""One live dispatch attempt per reply draft (dispatch-fence-1.2, a P6.4 review finding).

At most one attempt per draft may be `submitting`, `accepted` or `indeterminate`, so two concurrent final checks
can never both let the same draft through, and an indeterminate send can never be repeated under a new key.

Revision ID: 0029
Revises: 0028
Create Date: 2026-12-08
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0029"
down_revision: str | None = "0028"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # No send path exists yet (transport = 'simulation'), so existing rows cannot hold two live attempts for one
    # draft unless a test created them; the index creation fails loudly in that case instead of hiding it.
    op.create_index(
        "uq_dispatch_attempts_live_draft", "dispatch_attempts", ["organization_id", "reply_proposal_id"], unique=True,
        postgresql_where=sa.text("state IN ('submitting', 'accepted', 'indeterminate')"),
    )  # fmt: skip


def downgrade() -> None:
    op.drop_index("uq_dispatch_attempts_live_draft", table_name="dispatch_attempts")
