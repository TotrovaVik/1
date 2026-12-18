from datetime import datetime
from uuid import UUID

from sqlalchemy import delete, func, literal_column, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.projects.models import Project
from app.reviews.models import ReviewCycle, ReviewTask
from app.revisions.models import (
    DocumentKind,
    File,
    Revision,
    RevisionFile,
    RevisionNote,
)
from app.revisions.schemas import Document, Note, NoteView, ObjectInfo
from app.users.models import User


def document_list(revision_id):
    """Метаданные одной редакции в составе запроса карточки или поручения."""
    items = (
        select(File.id, File.original_name, File.byte_size, RevisionFile.document_kind)
        .join(RevisionFile, RevisionFile.file_id == File.id)
        .where(RevisionFile.revision_id == revision_id)
        .correlate_except(RevisionFile, File)
        .order_by((RevisionFile.document_kind == DocumentKind.CONTRACT).desc(), File.id)
        .subquery()
    )
    return (
        select(
            func.coalesce(
                func.json_agg(items.table_valued()), literal_column("'[]'::json")
            )
        )
        .scalar_subquery()
        .label("files")
    )


class RevisionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create_draft(self, project_id: int) -> int:
        revision = Revision(project_id=project_id)
        self._session.add(revision)
        await self._session.flush()
        return revision.id

    async def register(self, key: UUID, name: str, size: int, digest: bytes) -> int:
        file = File(storage_key=key, original_name=name, byte_size=size, sha256=digest)
        self._session.add(file)
        await self._session.flush()
        return file.id

    async def inventory(self) -> list[tuple[File, bool]]:
        linked = (
            select(RevisionFile.file_id).where(RevisionFile.file_id == File.id).exists()
        )
        rows = await self._session.execute(select(File, linked).order_by(File.id))
        return [(record, attached) for record, attached in rows]

    async def attach(self, revision_id: int, file_id: int, kind: DocumentKind) -> None:
        self._session.add(
            RevisionFile(
                revision_id=revision_id, file_id=file_id, document_kind=kind.value
            )
        )
        await self._session.flush()

    async def detach(self, revision_id: int, file_id: int) -> None:
        await self._session.execute(
            delete(RevisionFile).where(
                RevisionFile.revision_id == revision_id, RevisionFile.file_id == file_id
            )
        )

    async def download(
        self,
        revision_id: int,
        file_id: int,
        *,
        owner_id: int | None,
        developer_id: int | None,
    ) -> ObjectInfo | None:
        query = (
            select(File.storage_key, File.byte_size, File.original_name, File.sha256)
            .join(RevisionFile, RevisionFile.file_id == File.id)
            .join(Revision, Revision.id == RevisionFile.revision_id)
            .join(Project, Project.id == Revision.project_id)
            .where(Revision.id == revision_id, File.id == file_id)
        )
        if owner_id is not None:
            query = query.where(Project.owner_id == owner_id)
        if developer_id is not None:
            # Назначение относится к конкретной выданной редакции.
            issued = (
                select(ReviewCycle.id)
                .join(ReviewTask, ReviewTask.cycle_id == ReviewCycle.id)
                .where(
                    ReviewCycle.revision_id == RevisionFile.revision_id,
                    ReviewCycle.started_at.is_not(None),
                    ReviewTask.developer_id == developer_id,
                )
            )
            query = query.where(issued.exists())
        row = (await self._session.execute(query)).mappings().one_or_none()
        return ObjectInfo.model_validate(row) if row else None

    async def objects(self, revision_id: int) -> list[ObjectInfo]:
        rows = await self._session.execute(
            select(File.storage_key, File.byte_size, File.original_name, File.sha256)
            .join(RevisionFile, RevisionFile.file_id == File.id)
            .where(RevisionFile.revision_id == revision_id)
        )
        return [ObjectInfo.model_validate(row) for row in rows.mappings()]

    async def composition(self, revision_id: int) -> set[tuple[int, str]]:
        rows = await self._session.execute(
            select(RevisionFile.file_id, RevisionFile.document_kind).where(
                RevisionFile.revision_id == revision_id
            )
        )
        return {(row.file_id, row.document_kind) for row in rows}

    async def fix(self, project_id: int, revision_id: int, at: datetime) -> None:
        last = await self._session.scalar(
            select(func.max(Revision.number)).where(Revision.project_id == project_id)
        )
        await self._session.execute(
            update(Revision)
            .where(Revision.id == revision_id)
            .values(number=(last or 0) + 1, fixed_at=at)
        )

    async def discard_copy(self, revision_id: int) -> None:
        await self._session.execute(
            delete(RevisionFile).where(RevisionFile.revision_id == revision_id)
        )
        await self._session.execute(
            delete(Revision).where(
                Revision.id == revision_id, Revision.fixed_at.is_(None)
            )
        )

    async def copy_files(self, revision_id: int, files: list[Document]) -> None:
        self._session.add_all(
            RevisionFile(
                revision_id=revision_id,
                file_id=file.id,
                document_kind=file.document_kind.value,
            )
            for file in files
        )

    async def set_kind(
        self, revision_id: int, file_id: int, kind: DocumentKind
    ) -> None:
        await self._session.execute(
            update(RevisionFile)
            .where(
                RevisionFile.revision_id == revision_id, RevisionFile.file_id == file_id
            )
            .values(document_kind=kind.value)
        )

    async def documents(self, revision_id: int) -> list[Document]:
        rows = await self._session.execute(
            select(
                File.id, File.original_name, File.byte_size, RevisionFile.document_kind
            )
            .join(RevisionFile, RevisionFile.file_id == File.id)
            .where(RevisionFile.revision_id == revision_id)
            .order_by(File.id)
        )
        return [Document.model_validate(row) for row in rows.mappings()]

    async def fixed_project(self, revision_id: int) -> int | None:
        return await self._session.scalar(
            select(Revision.project_id).where(
                Revision.id == revision_id, Revision.fixed_at.is_not(None)
            )
        )

    async def add_note(
        self, revision_id: int, author_id: int, command: Note, at: datetime
    ) -> int | None:
        statement = (
            insert(RevisionNote)
            .values(
                revision_id=revision_id,
                author_id=author_id,
                created_at=at,
                **command.model_dump(),
            )
            .on_conflict_do_nothing(
                index_elements=[RevisionNote.author_id, RevisionNote.form_id]
            )
            .returning(RevisionNote.id)
        )
        return await self._session.scalar(statement)

    async def by_form(self, author_id: int, form_id: UUID) -> tuple[int, int] | None:
        row = (
            await self._session.execute(
                select(Revision.project_id, RevisionNote.id)
                .join(RevisionNote, RevisionNote.revision_id == Revision.id)
                .where(
                    RevisionNote.author_id == author_id, RevisionNote.form_id == form_id
                )
            )
        ).one_or_none()
        return (row[0], row[1]) if row else None

    async def notes(self, project_id: int) -> list[NoteView]:
        rows = await self._session.execute(
            select(
                RevisionNote.id,
                Revision.number.label("revision_number"),
                User.name.label("author"),
                RevisionNote.created_at,
                RevisionNote.body,
            )
            .select_from(RevisionNote)
            .join(Revision, Revision.id == RevisionNote.revision_id)
            .join(User, User.id == RevisionNote.author_id)
            .where(Revision.project_id == project_id)
            .order_by(RevisionNote.id)
        )
        return [NoteView.model_validate(row) for row in rows.mappings()]
