"""review_tasks

Revision ID: 8bee288881e5
Revises: 797e8abcc9ef
Create Date: 2026-12-13 07:09:35.147803+00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "8bee288881e5"
down_revision: str | Sequence[str] | None = "797e8abcc9ef"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "review_tasks",
        sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("cycle_id", sa.Integer(), nullable=False),
        sa.Column("developer_id", sa.Integer(), nullable=False),
        sa.Column("instruction", sa.Text(), nullable=True),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decision", sa.Text(), nullable=True),
        sa.Column("answer_text", sa.Text(), nullable=True),
        sa.Column("answered_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "(decision IS NULL AND answered_at IS NULL AND answer_text IS NULL) OR (decision IS NOT NULL AND decision IN ('agree','return') AND answered_at IS NOT NULL AND (decision <> 'return' OR answer_text IS NOT NULL) AND (answer_text IS NULL OR btrim(answer_text) <> ''))",
            name=op.f("ck_review_tasks_decision"),
        ),
        sa.CheckConstraint(
            "revoked_at IS NULL OR answered_at IS NULL OR answered_at >= revoked_at",
            name=op.f("ck_review_tasks_late"),
        ),
        sa.ForeignKeyConstraint(
            ["cycle_id"],
            ["review_cycles.id"],
            name=op.f("fk_review_tasks_cycle_id_review_cycles"),
        ),
        sa.ForeignKeyConstraint(
            ["developer_id"],
            ["users.id"],
            name=op.f("fk_review_tasks_developer_id_users"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_review_tasks")),
        sa.UniqueConstraint(
            "cycle_id",
            "developer_id",
            name=op.f("uq_review_tasks_cycle_id_developer_id"),
        ),
    )
    op.create_index(
        "ix_review_tasks_developer_id_cycle_id",
        "review_tasks",
        ["developer_id", "cycle_id"],
        unique=False,
    )
    op.create_index(
        "uq_review_tasks_effective_return",
        "review_tasks",
        ["cycle_id"],
        unique=True,
        postgresql_where=sa.text("decision = 'return' AND revoked_at IS NULL"),
    )
    op.create_table(
        "task_files",
        sa.Column("task_id", sa.Integer(), nullable=False),
        sa.Column("file_id", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["file_id"], ["files.id"], name=op.f("fk_task_files_file_id_files")
        ),
        sa.ForeignKeyConstraint(
            ["task_id"],
            ["review_tasks.id"],
            name=op.f("fk_task_files_task_id_review_tasks"),
        ),
        sa.PrimaryKeyConstraint("task_id", "file_id", name=op.f("pk_task_files")),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("task_files")
    op.drop_table("review_tasks")
