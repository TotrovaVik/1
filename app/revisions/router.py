from collections.abc import AsyncGenerator, Iterator
from typing import Annotated, BinaryIO
from urllib.parse import quote

from fastapi import APIRouter, Path, Request, Response
from fastapi.responses import RedirectResponse, StreamingResponse
from pydantic import ValidationError
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import ClientDisconnect

from app.core.config import settings
from app.core.errors import InvalidDocument, NotFound, StorageUnavailable, TooLarge
from app.core.web import (
    SESSION_COOKIE,
    form_key,
    problem,
    read_command,
    read_form,
    templates,
    verified_fields,
)
from app.db.session import SessionDep, TxDep
from app.files import storage
from app.projects.repository import ProjectRepository
from app.projects.schemas import AttachDocument, DraftAction
from app.reviews.repository import ReviewRepository
from app.revisions import service
from app.revisions.models import DocumentKind
from app.revisions.repository import RevisionRepository
from app.revisions.schemas import Note
from app.users.models import Role
from app.users.repository import UserRepository
from app.users.router import ActorDep
from app.users.service import authenticate

router = APIRouter(include_in_schema=False)
templates.env.globals["kinds"] = {
    DocumentKind.CONTRACT: "Основной договор",
    DocumentKind.SPEC: "Техническое задание",
    DocumentKind.WARRANTY: "Гарантии",
    DocumentKind.SLA: "SLA",
    DocumentKind.OTHER: "Другое приложение",
}
type Id = Annotated[int, Path(gt=0, le=2147483647)]


async def limited_body(request: Request) -> AsyncGenerator[bytes, None]:
    remaining = settings.upload_limit + settings.multipart_overhead
    length = request.headers.get("content-length")
    if length is not None:
        if not length.isascii() or not length.isdigit() or len(length) > 20:
            raise InvalidDocument("Не удалось определить размер запроса.")
        if int(length) > remaining:
            raise TooLarge
    async for chunk in request.stream():
        remaining -= len(chunk)
        if remaining < 0:
            raise TooLarge
        yield chunk


class UploadParser(MultiPartParser):
    """Файловые части в Starlette не ограничиваются max_part_size."""

    received = 0
    complete = False

    def on_part_data(self, data: bytes, start: int, end: int) -> None:
        if self._current_part.file is not None:
            self.received += end - start
            if self.received > settings.upload_limit:
                raise TooLarge
        super().on_part_data(data, start, end)

    def on_end(self) -> None:
        self.complete = True


async def _upload(
    request: Request, session: AsyncSession, project_id: int, file_id: int | None
) -> Response:
    users, projects = UserRepository(session), ProjectRepository(session)
    async with session.begin():
        actor = await authenticate(users, request.cookies.get(SESSION_COOKIE))
        await service.allow_upload(projects, actor.user, project_id, file_id)
    key = form_key(request)
    if (
        request.headers.get("content-type", "").split(";")[0].strip().lower()
        != "multipart/form-data"
    ):
        raise InvalidDocument("Выберите один документ.")
    parser = UploadParser(
        request.headers,
        limited_body(request),
        max_files=1,
        max_fields=4,
        max_part_size=settings.multipart_overhead,
    )
    try:
        form = await parser.parse()
    except (MultiPartException, ClientDisconnect) as exc:
        raise InvalidDocument(
            "Не удалось принять файл. Загрузите один документ целиком."
        ) from exc
    except OSError as exc:
        raise StorageUnavailable from exc
    try:
        if not parser.complete:
            for incomplete in parser._files_to_close_on_error:
                incomplete.close()
            raise InvalidDocument("Передача файла прервана.")
        fields = verified_fields(form, key)
        source = fields.pop("file", None)
        if (
            not isinstance(source, UploadFile)
            or not source.filename
            or "\\" in source.headers.get("content-disposition", "")
        ):
            raise InvalidDocument("Нужен один файл с безопасным именем.")
        try:
            command = AttachDocument.model_validate(fields)
        except ValidationError:
            raise InvalidDocument(
                "Проверьте вид документа и версию черновика."
            ) from None
        async with storage.stage(source.file, source.filename) as item:
            try:
                async with session.begin():
                    await service.attach_document(
                        users,
                        projects,
                        RevisionRepository(session),
                        actor,
                        project_id,
                        command,
                        item,
                        file_id,
                    )
                    await session.flush()
                    # После начала COMMIT потеря соединения уже не доказывает откат.
                    item.keep = True
            except IntegrityError:
                item.keep = False
                raise
            except DBAPIError as exc:
                if not exc.connection_invalidated:
                    raise
                return problem(
                    request,
                    503,
                    "Не удалось подтвердить загрузку. Обновите карточку перед повтором.",
                )
    finally:
        await form.close()
    return RedirectResponse(request.url_for("project", project_id=project_id), 303)


@router.post("/projects/{project_id}/draft/files")
async def upload_document(
    request: Request, session: SessionDep, project_id: Id
) -> Response:
    return await _upload(request, session, project_id, None)


@router.post("/projects/{project_id}/draft/files/{file_id}/replace")
async def replace_document(
    request: Request, session: SessionDep, project_id: Id, file_id: Id
) -> Response:
    return await _upload(request, session, project_id, file_id)


@router.post("/projects/{project_id}/draft/files/{file_id}/remove")
async def remove_document(
    request: Request, session: TxDep, actor: ActorDep, project_id: Id, file_id: Id
) -> Response:
    try:
        command = DraftAction.model_validate(await read_form(request))
    except ValidationError:
        return problem(request, 422, "Проверьте выбранное вложение и версию черновика.")
    await service.remove_document(
        UserRepository(session),
        ProjectRepository(session),
        RevisionRepository(session),
        actor,
        project_id,
        command,
        file_id,
    )
    return RedirectResponse(request.url_for("project", project_id=project_id), 303)


def chunks(file: BinaryIO) -> Iterator[bytes]:
    with file:
        while chunk := file.read(128 * 1024):
            yield chunk


@router.get("/revisions/{revision_id}/files/{file_id}")
async def download_file(
    request: Request, session: SessionDep, revision_id: Id, file_id: Id
) -> Response:
    async with session.begin():
        actor = await authenticate(
            UserRepository(session), request.cookies.get(SESSION_COOKIE)
        )
        obj = await service.download(
            RevisionRepository(session), actor.user, revision_id, file_id
        )
    file = await run_in_threadpool(
        storage.open_object, obj.storage_key, obj.byte_size, obj.sha256
    )
    return StreamingResponse(
        chunks(file),
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": "attachment; filename*=UTF-8''"
            + quote(obj.original_name, safe=""),
            "Content-Length": str(obj.byte_size),
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/projects/{project_id}/draft/files/{file_id}/kind")
async def change_kind(
    request: Request, session: TxDep, actor: ActorDep, project_id: Id, file_id: Id
) -> Response:
    command = await read_command(
        request, AttachDocument, "Проверьте вид документа и версию черновика."
    )
    await service.change_kind(
        UserRepository(session),
        ProjectRepository(session),
        RevisionRepository(session),
        actor,
        project_id,
        file_id,
        command,
    )
    return RedirectResponse(request.url_for("project", project_id=project_id), 303)


@router.post("/projects/{project_id}/draft/files/{file_id}/restore")
async def restore_file(
    request: Request, session: TxDep, actor: ActorDep, project_id: Id, file_id: Id
) -> Response:
    command = await read_command(request, DraftAction, "Проверьте версию черновика.")
    await service.restore_file(
        UserRepository(session),
        ProjectRepository(session),
        RevisionRepository(session),
        ReviewRepository(session),
        actor,
        project_id,
        file_id,
        command,
    )
    return RedirectResponse(request.url_for("project", project_id=project_id), 303)


@router.post("/revisions/{revision_id}/notes")
async def add_note(
    request: Request, session: TxDep, actor: ActorDep, revision_id: Id
) -> Response:
    if actor.user.role == Role.DEVELOPER:
        raise NotFound
    command = await read_command(
        request, Note, "Введите текст заметки и проверьте форму."
    )
    project_id, note_id = await service.add_note(
        UserRepository(session),
        ProjectRepository(session),
        RevisionRepository(session),
        actor,
        revision_id,
        command,
    )
    url = request.url_for("project", project_id=project_id)
    return RedirectResponse(f"{url}#note-{note_id}", 303)
