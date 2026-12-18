from datetime import datetime
from enum import StrEnum
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    LargeBinary,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class Revision(Base):
    __tablename__ = "revisions"
    __table_args__ = (
        UniqueConstraint("project_id", "number", postgresql_nulls_not_distinct=True),
        UniqueConstraint("project_id", "id"),
        CheckConstraint(
            "(number IS NULL) = (fixed_at IS NULL) AND (number IS NULL OR number > 0)",
            name="fixed",
        ),
    )
    id: Mapped[int] = mapped_column(Identity(), primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"))
    number: Mapped[int | None]
    fixed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DocumentKind(StrEnum):
    CONTRACT = "contract"
    SPEC = "spec"
    WARRANTY = "warranty"
    SLA = "sla"
    OTHER = "other"


class File(Base):
    __tablename__ = "files"
    __table_args__ = (
        CheckConstraint("btrim(original_name) <> ''", name="name"),
        CheckConstraint("byte_size > 0", name="size"),
        CheckConstraint("octet_length(sha256) = 32", name="digest"),
    )
    id: Mapped[int] = mapped_column(Identity(), primary_key=True)
    storage_key: Mapped[UUID] = mapped_column(Uuid, unique=True)
    original_name: Mapped[str] = mapped_column(Text)
    byte_size: Mapped[int]
    sha256: Mapped[bytes] = mapped_column(LargeBinary)


class RevisionFile(Base):
    __tablename__ = "revision_files"
    __table_args__ = (
        CheckConstraint(
            "document_kind IN ('contract','spec','warranty','sla','other')", name="kind"
        ),
        Index(
            "uq_revision_files_contract",
            "revision_id",
            unique=True,
            postgresql_where=text("document_kind = 'contract'"),
        ),
    )
    revision_id: Mapped[int] = mapped_column(
        ForeignKey("revisions.id"), primary_key=True
    )
    file_id: Mapped[int] = mapped_column(ForeignKey("files.id"), primary_key=True)
    document_kind: Mapped[str] = mapped_column(Text)


class RevisionNote(Base):
    __tablename__ = "revision_notes"
    __table_args__ = (
        UniqueConstraint("author_id", "form_id"),
        CheckConstraint("btrim(body) <> ''", name="body"),
        Index("ix_revision_notes_revision_id_created_at", "revision_id", "created_at"),
    )
    id: Mapped[int] = mapped_column(Identity(), primary_key=True)
    revision_id: Mapped[int] = mapped_column(ForeignKey("revisions.id"))
    author_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    form_id: Mapped[UUID] = mapped_column(Uuid)
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
