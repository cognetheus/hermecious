"""Offer revision pointers stay on their own offer; one published revision per offer (audit F031).

- `offer_revisions` gains UNIQUE(organization_id, offer_id, id) (additive) so the offer -> revision pointers can name
  the offer as well as the organization.
- `fk_offers_org_current_draft` and `fk_offers_org_published` are rebuilt over
  (organization_id, id, *_revision_id) -> offer_revisions(organization_id, offer_id, id): a pointer can no longer
  reference another offer's revision in the same organization.
- A partial unique index allows at most one `published` revision per offer, so raw SQL cannot leave a split-brain
  active revision (the immutability trigger alone allows draft -> published).

No application path produces the states these refuse; the upgrade fails loudly if a database already holds one,
instead of hiding it.

Revision ID: 0030
Revises: 0029
Create Date: 2026-12-09
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0030"
down_revision: str | None = "0029"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

POINTERS = (
    ("fk_offers_org_current_draft", "current_draft_revision_id"),
    ("fk_offers_org_published", "published_revision_id"),
)


def upgrade() -> None:
    op.create_unique_constraint(
        op.f("uq_offer_revisions_organization_id_offer_id_id"), "offer_revisions", ["organization_id", "offer_id", "id"]
    )
    for name, column in POINTERS:
        op.drop_constraint(name, "offers", type_="foreignkey")
        op.create_foreign_key(
            name, "offers", "offer_revisions", ["organization_id", "id", column], ["organization_id", "offer_id", "id"]
        )
    op.create_index(
        "uq_offer_revisions_one_published", "offer_revisions", ["offer_id"], unique=True,
        postgresql_where=sa.text("state = 'published'"),
    )  # fmt: skip


def downgrade() -> None:
    op.drop_index("uq_offer_revisions_one_published", table_name="offer_revisions")
    for name, column in POINTERS:
        op.drop_constraint(name, "offers", type_="foreignkey")
        op.create_foreign_key(name, "offers", "offer_revisions", ["organization_id", column], ["organization_id", "id"])
    op.drop_constraint(op.f("uq_offer_revisions_organization_id_offer_id_id"), "offer_revisions", type_="unique")
