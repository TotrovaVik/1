"""documents

Revision ID: 797e8abcc9ef
Revises: 8e799756edfc
Create Date: 2026-12-13 06:58:37.038489+00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "797e8abcc9ef"
down_revision: str | Sequence[str] | None = "8e799756edfc"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "files",
        sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("storage_key", sa.Uuid(), nullable=False),
        sa.Column("original_name", sa.Text(), nullable=False),
        sa.Column("byte_size", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.LargeBinary(), nullable=False),
        sa.CheckConstraint("btrim(original_name) <> ''", name=op.f("ck_files_name")),
        sa.CheckConstraint("byte_size > 0", name=op.f("ck_files_size")),
        sa.CheckConstraint("octet_length(sha256) = 32", name=op.f("ck_files_digest")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_files")),
        sa.UniqueConstraint("storage_key", name=op.f("uq_files_storage_key")),
    )
    op.create_table(
        "revision_files",
        sa.Column("revision_id", sa.Integer(), nullable=False),
        sa.Column("file_id", sa.Integer(), nullable=False),
        sa.Column("document_kind", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "document_kind IN ('contract','spec','warranty','sla','other')",
            name=op.f("ck_revision_files_kind"),
        ),
        sa.ForeignKeyConstraint(
            ["file_id"], ["files.id"], name=op.f("fk_revision_files_file_id_files")
        ),
        sa.ForeignKeyConstraint(
            ["revision_id"],
            ["revisions.id"],
            name=op.f("fk_revision_files_revision_id_revisions"),
        ),
        sa.PrimaryKeyConstraint(
            "revision_id", "file_id", name=op.f("pk_revision_files")
        ),
    )
    op.create_index(
        "uq_revision_files_contract",
        "revision_files",
        ["revision_id"],
        unique=True,
        postgresql_where=sa.text("document_kind = 'contract'"),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("revision_files")
    op.drop_table("files")
