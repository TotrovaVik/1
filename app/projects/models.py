from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class Project(Base):
    __tablename__ = "projects"
    __table_args__ = (
        UniqueConstraint("owner_id", "form_id"),
        CheckConstraint("draft_version > 0", name="version"),
        CheckConstraint("predecessor_id < id", name="predecessor"),
        CheckConstraint(
            "(closed_at IS NULL AND closed_by_id IS NULL AND close_reason IS NULL) "
            "OR (closed_at IS NOT NULL AND closed_by_id IS NOT NULL "
            "AND close_reason IS NOT NULL AND btrim(close_reason) <> '')",
            name="closure",
        ),
    )
    id: Mapped[int] = mapped_column(Identity(), primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    form_id: Mapped[UUID] = mapped_column(Uuid)
    name: Mapped[str | None] = mapped_column(Text)
    customer_name: Mapped[str | None] = mapped_column(Text)
    predecessor_id: Mapped[int | None] = mapped_column(
        ForeignKey("projects.id"), index=True
    )
    draft_version: Mapped[int] = mapped_column(server_default=text("1"))
    closed_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    close_reason: Mapped[str | None] = mapped_column(Text)
