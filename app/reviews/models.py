from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class CycleState(StrEnum):
    DRAFT = "draft"
    TECHNICAL = "technical"
    APPROVAL = "approval"
    RETURNED_BY_DEVELOPER = "returned_by_developer"
    RETURNED_BY_HEAD = "returned_by_head"
    WITHDRAWN = "withdrawn"
    APPROVED = "approved"
    STOPPED = "stopped"


class ReviewCycle(Base):
    __tablename__ = "review_cycles"
    __table_args__ = (
        ForeignKeyConstraint(
            ["project_id", "revision_id"], ["revisions.project_id", "revisions.id"]
        ),
        UniqueConstraint("project_id", "number"),
        CheckConstraint(
            "state IN ('draft','technical','approval','returned_by_developer',"
            "'returned_by_head','withdrawn','approved','stopped')",
            name="state",
        ),
        CheckConstraint(
            "(number IS NULL) = (started_at IS NULL) "
            "AND (number IS NULL OR number > 0) "
            "AND (state = 'stopped' OR (state = 'draft') = (started_at IS NULL))",
            name="start",
        ),
        CheckConstraint(
            "(finished_at IS NULL) = (state IN ('draft','technical','approval')) "
            "AND (started_at IS NULL OR finished_at IS NULL OR finished_at >= started_at)",
            name="finish",
        ),
        CheckConstraint(
            "(submitted_at IS NULL AND state NOT IN ('approval','approved','returned_by_head')) "
            "OR (submitted_at IS NOT NULL AND started_at IS NOT NULL "
            "AND state IN ('approval','approved','returned_by_head','withdrawn','stopped') "
            "AND submitted_at >= started_at "
            "AND (finished_at IS NULL OR finished_at >= submitted_at))",
            name="submission",
        ),
        CheckConstraint(
            "(actor_id IS NOT NULL) = (state IN ('approved','returned_by_head','withdrawn')) "
            "AND (resolution IS NULL OR (actor_id IS NOT NULL AND btrim(resolution) <> '')) "
            "AND (state NOT IN ('withdrawn','returned_by_head') OR resolution IS NOT NULL)",
            name="actor",
        ),
        Index(
            "uq_review_cycles_open",
            "project_id",
            unique=True,
            postgresql_where=text("finished_at IS NULL"),
        ),
        Index(
            "uq_review_cycles_approved",
            "project_id",
            unique=True,
            postgresql_where=text("state = 'approved'"),
        ),
        Index(
            "ix_review_cycles_finished_at",
            "finished_at",
            postgresql_where=text("finished_at IS NOT NULL"),
        ),
    )
    id: Mapped[int] = mapped_column(Identity(), primary_key=True)
    project_id: Mapped[int]
    revision_id: Mapped[int] = mapped_column(index=True)
    number: Mapped[int | None]
    state: Mapped[str] = mapped_column(Text)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    actor_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    resolution: Mapped[str | None] = mapped_column(Text)


class Decision(StrEnum):
    AGREE = "agree"
    RETURN = "return"


class ReviewTask(Base):
    __tablename__ = "review_tasks"
    __table_args__ = (
        UniqueConstraint("cycle_id", "developer_id"),
        CheckConstraint(
            "(decision IS NULL AND answered_at IS NULL AND answer_text IS NULL) OR "
            "(decision IS NOT NULL AND decision IN ('agree','return') "
            "AND answered_at IS NOT NULL AND (decision <> 'return' OR answer_text IS NOT NULL) "
            "AND (answer_text IS NULL OR btrim(answer_text) <> ''))",
            name="decision",
        ),
        CheckConstraint(
            "revoked_at IS NULL OR answered_at IS NULL OR answered_at >= revoked_at",
            name="late",
        ),
        Index("ix_review_tasks_developer_id_cycle_id", "developer_id", "cycle_id"),
        Index(
            "uq_review_tasks_effective_return",
            "cycle_id",
            unique=True,
            postgresql_where=text("decision = 'return' AND revoked_at IS NULL"),
        ),
    )
    id: Mapped[int] = mapped_column(Identity(), primary_key=True)
    cycle_id: Mapped[int] = mapped_column(ForeignKey("review_cycles.id"))
    developer_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    instruction: Mapped[str | None] = mapped_column(Text)
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decision: Mapped[str | None] = mapped_column(Text)
    answer_text: Mapped[str | None] = mapped_column(Text)
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TaskFile(Base):
    __tablename__ = "task_files"
    task_id: Mapped[int] = mapped_column(
        ForeignKey("review_tasks.id"), primary_key=True
    )
    file_id: Mapped[int] = mapped_column(ForeignKey("files.id"), primary_key=True)
