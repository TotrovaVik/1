"""project_drafts

Revision ID: 8e799756edfc
Revises: b30e5cd8912a
Create Date: 2026-12-13 05:47:17.963435+00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "8e799756edfc"
down_revision: str | Sequence[str] | None = "b30e5cd8912a"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "projects",
        sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column("form_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.Text(), nullable=True),
        sa.Column("customer_name", sa.Text(), nullable=True),
        sa.Column("predecessor_id", sa.Integer(), nullable=True),
        sa.Column(
            "draft_version", sa.Integer(), server_default=sa.text("1"), nullable=False
        ),
        sa.Column("closed_by_id", sa.Integer(), nullable=True),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("close_reason", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "(closed_at IS NULL AND closed_by_id IS NULL AND close_reason IS NULL) OR (closed_at IS NOT NULL AND closed_by_id IS NOT NULL AND close_reason IS NOT NULL AND btrim(close_reason) <> '')",
            name=op.f("ck_projects_closure"),
        ),
        sa.CheckConstraint("draft_version > 0", name=op.f("ck_projects_version")),
        sa.CheckConstraint("predecessor_id < id", name=op.f("ck_projects_predecessor")),
        sa.ForeignKeyConstraint(
            ["closed_by_id"], ["users.id"], name=op.f("fk_projects_closed_by_id_users")
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"], ["users.id"], name=op.f("fk_projects_owner_id_users")
        ),
        sa.ForeignKeyConstraint(
            ["predecessor_id"],
            ["projects.id"],
            name=op.f("fk_projects_predecessor_id_projects"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_projects")),
        sa.UniqueConstraint(
            "owner_id", "form_id", name=op.f("uq_projects_owner_id_form_id")
        ),
    )
    op.create_index(
        op.f("ix_projects_predecessor_id"), "projects", ["predecessor_id"], unique=False
    )
    op.create_table(
        "revisions",
        sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("project_id", sa.Integer(), nullable=False),
        sa.Column("number", sa.Integer(), nullable=True),
        sa.Column("fixed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "(number IS NULL) = (fixed_at IS NULL) AND (number IS NULL OR number > 0)",
            name=op.f("ck_revisions_fixed"),
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_revisions_project_id_projects"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_revisions")),
        sa.UniqueConstraint(
            "project_id", "id", name=op.f("uq_revisions_project_id_id")
        ),
        sa.UniqueConstraint(
            "project_id",
            "number",
            name=op.f("uq_revisions_project_id_number"),
            postgresql_nulls_not_distinct=True,
        ),
    )
    op.create_table(
        "review_cycles",
        sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("project_id", sa.Integer(), nullable=False),
        sa.Column("revision_id", sa.Integer(), nullable=False),
        sa.Column("number", sa.Integer(), nullable=True),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("actor_id", sa.Integer(), nullable=True),
        sa.Column("resolution", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "(actor_id IS NOT NULL) = (state IN ('approved','returned_by_head','withdrawn')) AND (resolution IS NULL OR (actor_id IS NOT NULL AND btrim(resolution) <> '')) AND (state NOT IN ('withdrawn','returned_by_head') OR resolution IS NOT NULL)",
            name=op.f("ck_review_cycles_actor"),
        ),
        sa.CheckConstraint(
            "(finished_at IS NULL) = (state IN ('draft','technical','approval')) AND (started_at IS NULL OR finished_at IS NULL OR finished_at >= started_at)",
            name=op.f("ck_review_cycles_finish"),
        ),
        sa.CheckConstraint(
            "(number IS NULL) = (started_at IS NULL) AND (number IS NULL OR number > 0) AND (state = 'stopped' OR (state = 'draft') = (started_at IS NULL))",
            name=op.f("ck_review_cycles_start"),
        ),
        sa.CheckConstraint(
            "(submitted_at IS NULL AND state NOT IN ('approval','approved','returned_by_head')) OR (submitted_at IS NOT NULL AND started_at IS NOT NULL AND state IN ('approval','approved','returned_by_head','withdrawn','stopped') AND submitted_at >= started_at AND (finished_at IS NULL OR finished_at >= submitted_at))",
            name=op.f("ck_review_cycles_submission"),
        ),
        sa.CheckConstraint(
            "state IN ('draft','technical','approval','returned_by_developer','returned_by_head','withdrawn','approved','stopped')",
            name=op.f("ck_review_cycles_state"),
        ),
        sa.ForeignKeyConstraint(
            ["actor_id"], ["users.id"], name=op.f("fk_review_cycles_actor_id_users")
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "revision_id"],
            ["revisions.project_id", "revisions.id"],
            name=op.f("fk_review_cycles_project_id_revision_id_revisions"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_review_cycles")),
        sa.UniqueConstraint(
            "project_id", "number", name=op.f("uq_review_cycles_project_id_number")
        ),
    )
    op.create_index(
        "ix_review_cycles_finished_at",
        "review_cycles",
        ["finished_at"],
        unique=False,
        postgresql_where=sa.text("finished_at IS NOT NULL"),
    )
    op.create_index(
        op.f("ix_review_cycles_revision_id"),
        "review_cycles",
        ["revision_id"],
        unique=False,
    )
    op.create_index(
        "uq_review_cycles_approved",
        "review_cycles",
        ["project_id"],
        unique=True,
        postgresql_where=sa.text("state = 'approved'"),
    )
    op.create_index(
        "uq_review_cycles_open",
        "review_cycles",
        ["project_id"],
        unique=True,
        postgresql_where=sa.text("finished_at IS NULL"),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("review_cycles")
    op.drop_table("revisions")
    op.drop_table("projects")
