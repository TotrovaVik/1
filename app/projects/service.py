from app.core.errors import AccessDenied, ConflictError, NotFound
from app.projects.models import Project
from app.projects.repository import ProjectRepository
from app.projects.schemas import (
    CreateProject,
    DraftAction,
    EditDraft,
    Predecessor,
    ProjectCard,
    ProjectLink,
)
from app.reviews.repository import ReviewRepository
from app.revisions.repository import RevisionRepository
from app.users.models import Role
from app.users.repository import UserRepository
from app.users.schemas import Employee
from app.users.service import Actor, lock_actor, require_role


class ProjectConflict(ConflictError):
    def __init__(
        self,
        message: str,
        card: ProjectCard,
        viewer: Employee,
        submitted: EditDraft | None = None,
        *,
        note_id: int | None = None,
    ):
        super().__init__(message)
        self.card = card
        self.viewer = viewer
        self.submitted = submitted
        self.note_id = note_id


async def list_projects(
    projects: ProjectRepository, viewer: Employee
) -> list[ProjectCard]:
    if viewer.role == Role.HEAD:
        return await projects.cards(owner_id=None)
    require_role(viewer, Role.MANAGER)
    return await projects.cards(owner_id=viewer.id)


async def get_card(
    projects: ProjectRepository, viewer: Employee, project_id: int
) -> ProjectCard:
    if viewer.role == Role.DEVELOPER:
        raise NotFound
    owner_id = None if viewer.role == Role.HEAD else viewer.id
    cards = await projects.cards(owner_id=owner_id, project_id=project_id)
    if not cards:
        raise NotFound
    return cards[0]


async def create_project(
    users: UserRepository,
    projects: ProjectRepository,
    revisions: RevisionRepository,
    reviews: ReviewRepository,
    actor: Actor,
    command: CreateProject,
) -> int:
    require_role(actor.user, Role.MANAGER)
    viewer = await lock_actor(users, actor)
    require_role(viewer, Role.MANAGER)
    project_id = await projects.create(viewer.id, command)
    if project_id is None:
        original = await projects.by_form(viewer.id, command.form_id)
        if original is None:
            raise NotFound
        card = await get_card(projects, viewer, original)
        raise ProjectConflict(
            "Эта форма уже отправлена. Показана ранее созданная карточка.", card, viewer
        )
    revision_id = await revisions.create_draft(project_id)
    await reviews.create_draft(project_id, revision_id)
    return project_id


async def lock_owned_card(
    projects: ProjectRepository, actor: Actor, project_id: int
) -> tuple[Project, ProjectCard]:
    if actor.user.role == Role.DEVELOPER:
        raise NotFound
    if actor.user.role != Role.MANAGER:
        raise AccessDenied
    project = await projects.lock(project_id, actor.user.id)
    if project is None:
        raise NotFound
    return project, await get_card(projects, actor.user, project_id)


def check_draft(card: ProjectCard, viewer: Employee, command: DraftAction) -> None:
    require_role(viewer, Role.MANAGER)
    if card.owner_id != viewer.id:
        raise NotFound
    check_draft_version(card, viewer, command)


def check_draft_version(
    card: ProjectCard, viewer: Employee, command: DraftAction
) -> None:
    submitted = command if isinstance(command, EditDraft) else None
    if not card.editable:
        raise ProjectConflict(
            "Этот черновик больше недоступен для правки.", card, viewer, submitted
        )
    if (
        command.draft_cycle_id != card.cycle_id
        or command.draft_version != card.draft_version
    ):
        raise ProjectConflict(
            "Черновик изменился. Ваши правки не сохранены. Сверьте их с текущими данными.",
            card,
            viewer,
            submitted,
        )


async def lock_draft(
    users: UserRepository,
    projects: ProjectRepository,
    actor: Actor,
    project_id: int,
    command: DraftAction,
) -> tuple[Project, ProjectCard]:
    project, card = await lock_owned_card(projects, actor, project_id)
    check_draft(card, await lock_actor(users, actor), command)
    return project, card


async def edit_draft(
    users: UserRepository,
    projects: ProjectRepository,
    actor: Actor,
    project_id: int,
    command: EditDraft,
) -> None:
    project, card = await lock_draft(users, projects, actor, project_id, command)
    if not card.editable_details:
        raise ProjectConflict(
            "После первой отправки реквизиты изменить нельзя.",
            card,
            actor.user,
            command,
        )
    if "name" in command.model_fields_set:
        project.name = command.name
    if "customer_name" in command.model_fields_set:
        project.customer_name = command.customer_name
    project.draft_version += 1


async def project_links(
    projects: ProjectRepository, viewer: Employee, card: ProjectCard
) -> tuple[list[ProjectLink], list[ProjectLink]]:
    if viewer.role != Role.HEAD and (
        viewer.role != Role.MANAGER or viewer.id != card.owner_id
    ):
        raise NotFound
    linked = await projects.linked(
        card.id, None if viewer.role == Role.HEAD else viewer.id
    )
    options = []
    if card.editable_details and not card.has_predecessor:
        options = await projects.candidates(card, cross_owner=viewer.role == Role.HEAD)
    return linked, options


async def link_predecessor(
    users: UserRepository,
    projects: ProjectRepository,
    actor: Actor,
    project_id: int,
    command: Predecessor,
) -> None:
    if actor.user.role == Role.DEVELOPER:
        raise NotFound
    previous_id = command.predecessor_id
    if previous_id >= project_id:
        raise ConflictError("Предшественник должен быть создан раньше этой карточки.")
    pair = await projects.lock_pair(
        project_id,
        previous_id,
        actor.user.id if actor.user.role == Role.MANAGER else None,
    )
    if len(pair) != 2:
        raise NotFound
    viewer = await lock_actor(users, actor)
    card = await get_card(projects, viewer, project_id)
    predecessor = await get_card(projects, viewer, previous_id)
    if (card.owner_id != predecessor.owner_id) != (viewer.role == Role.HEAD):
        raise AccessDenied
    check_draft_version(card, viewer, command)
    if card.has_predecessor or card.started or not predecessor.terminal:
        raise ProjectConflict(
            "Связать можно один раз до первой отправки с завершённым проектом.",
            card,
            viewer,
        )
    project = pair[project_id]
    project.predecessor_id = previous_id
    project.draft_version += 1
