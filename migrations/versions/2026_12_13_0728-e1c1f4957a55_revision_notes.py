"""revision_notes

Revision ID: e1c1f4957a55
Revises: 8bee288881e5
Create Date: 2026-12-13 07:28:53.633691+00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e1c1f4957a55"
down_revision: str | Sequence[str] | None = "8bee288881e5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "revision_notes",
        sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("revision_id", sa.Integer(), nullable=False),
        sa.Column("author_id", sa.Integer(), nullable=False),
        sa.Column("form_id", sa.Uuid(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("btrim(body) <> ''", name=op.f("ck_revision_notes_body")),
        sa.ForeignKeyConstraint(
            ["author_id"], ["users.id"], name=op.f("fk_revision_notes_author_id_users")
        ),
        sa.ForeignKeyConstraint(
            ["revision_id"],
            ["revisions.id"],
            name=op.f("fk_revision_notes_revision_id_revisions"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_revision_notes")),
        sa.UniqueConstraint(
            "author_id", "form_id", name=op.f("uq_revision_notes_author_id_form_id")
        ),
    )
    op.create_index(
        "ix_revision_notes_revision_id_created_at",
        "revision_notes",
        ["revision_id", "created_at"],
        unique=False,
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("revision_notes")
