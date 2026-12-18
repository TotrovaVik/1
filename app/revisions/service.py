from app.core.errors import NotFound
from app.core.time import Clock, now
from app.files.storage import StagedFile
from app.projects.repository import ProjectRepository
from app.projects.schemas import AttachDocument, DraftAction, ProjectCard
from app.projects.service import ProjectConflict, get_card, lock_draft
from app.reviews.repository import ReviewRepository
from app.revisions.models import DocumentKind
from app.revisions.repository import RevisionRepository
from app.revisions.schemas import Document, Note, ObjectInfo
from app.users.models import Role
from app.users.repository import UserRepository
from app.users.schemas import Employee
from app.users.service import Actor, lock_actor, require_role


def check_target(card: ProjectCard, file_id: int | None) -> None:
    if file_id is not None and not any(f.id == file_id for f in card.files):
        raise NotFound


async def allow_upload(
    projects: ProjectRepository, viewer: Employee, project_id: int, file_id: int | None
) -> None:
    card = await get_card(projects, viewer, project_id)
    require_role(viewer, Role.MANAGER)
    if not card.editable:
        raise ProjectConflict("Этот комплект больше нельзя изменить.", card, viewer)
    check_target(card, file_id)


def _check_contract(
    card: ProjectCard, viewer: Employee, kind: DocumentKind, replace_id: int | None
) -> None:
    if kind == DocumentKind.CONTRACT and any(
        f.document_kind == DocumentKind.CONTRACT and f.id != replace_id
        for f in card.files
    ):
        raise ProjectConflict(
            "Основной договор уже есть. Используйте «Заменить».", card, viewer
        )


async def attach_document(
    users: UserRepository,
    projects: ProjectRepository,
    revisions: RevisionRepository,
    actor: Actor,
    project_id: int,
    command: AttachDocument,
    upload: StagedFile,
    replace_id: int | None = None,
) -> int:
    project, card = await lock_draft(users, projects, actor, project_id, command)
    check_target(card, replace_id)
    _check_contract(card, actor.user, command.document_kind, replace_id)
    upload.publish()
    file_id = await revisions.register(
        upload.key, upload.name, upload.size, upload.digest
    )
    if replace_id is not None:
        await revisions.detach(card.revision_id, replace_id)
    await revisions.attach(card.revision_id, file_id, command.document_kind)
    project.draft_version += 1
    return file_id


async def remove_document(
    users: UserRepository,
    projects: ProjectRepository,
    revisions: RevisionRepository,
    actor: Actor,
    project_id: int,
    command: DraftAction,
    file_id: int,
) -> None:
    project, card = await lock_draft(users, projects, actor, project_id, command)
    check_target(card, file_id)
    await revisions.detach(card.revision_id, file_id)
    project.draft_version += 1


async def download(
    revisions: RevisionRepository, viewer: Employee, revision_id: int, file_id: int
) -> ObjectInfo:
    obj = await revisions.download(
        revision_id,
        file_id,
        owner_id=viewer.id if viewer.role == Role.MANAGER else None,
        developer_id=viewer.id if viewer.role == Role.DEVELOPER else None,
    )
    if obj is None:
        raise NotFound
    return obj


async def change_kind(
    users: UserRepository,
    projects: ProjectRepository,
    revisions: RevisionRepository,
    actor: Actor,
    project_id: int,
    file_id: int,
    command: AttachDocument,
) -> None:
    project, card = await lock_draft(users, projects, actor, project_id, command)
    check_target(card, file_id)
    _check_contract(card, actor.user, command.document_kind, file_id)
    await revisions.set_kind(card.revision_id, file_id, command.document_kind)
    project.draft_version += 1


async def previous_files(
    revisions: RevisionRepository, reviews: ReviewRepository, card: ProjectCard
) -> list[Document]:
    if not card.editable or not card.started:
        return []
    last = await reviews.last_launch(card.id)
    if last is None:
        return []
    current = {file.id for file in card.files}
    return [
        file
        for file in await revisions.documents(last.revision_id)
        if file.id not in current
    ]


async def restore_file(
    users: UserRepository,
    projects: ProjectRepository,
    revisions: RevisionRepository,
    reviews: ReviewRepository,
    actor: Actor,
    project_id: int,
    file_id: int,
    command: DraftAction,
) -> None:
    project, card = await lock_draft(users, projects, actor, project_id, command)
    options = await previous_files(revisions, reviews, card)
    document = next((item for item in options if item.id == file_id), None)
    if document is None:
        raise NotFound
    _check_contract(card, actor.user, document.document_kind, None)
    await revisions.attach(card.revision_id, file_id, document.document_kind)
    project.draft_version += 1


async def add_note(
    users: UserRepository,
    projects: ProjectRepository,
    revisions: RevisionRepository,
    actor: Actor,
    revision_id: int,
    command: Note,
    *,
    clock: Clock = now,
) -> tuple[int, int]:
    if actor.user.role == Role.DEVELOPER:
        raise NotFound
    require_role(actor.user, Role.MANAGER)
    pid = await revisions.fixed_project(revision_id)
    if pid is None or await projects.lock(pid, actor.user.id) is None:
        raise NotFound
    viewer = await lock_actor(users, actor)
    require_role(viewer, Role.MANAGER)
    if await revisions.fixed_project(revision_id) != pid:
        raise NotFound
    card = await get_card(projects, viewer, pid)
    if not card.terminal:
        note_id = await revisions.add_note(revision_id, viewer.id, command, clock())
        if note_id is not None:
            return pid, note_id
    result = await revisions.by_form(viewer.id, command.form_id)
    if result is None:
        raise ProjectConflict(
            "У завершённого проекта нельзя добавлять заметки.", card, viewer
        )
    original = await get_card(projects, viewer, result[0])
    raise ProjectConflict("Заметка уже сохранена.", original, viewer, note_id=result[1])
