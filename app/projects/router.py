from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Path, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import ValidationError

from app.core.config import settings
from app.core.time import now
from app.core.web import (
    SESSION_COOKIE,
    csrf_token,
    page,
    problem,
    read_command,
    read_form,
)
from app.db.session import SnapshotDep, TxDep
from app.projects import service
from app.projects.history import Entry, timeline
from app.projects.repository import ProjectRepository
from app.projects.schemas import (
    CreateProject,
    EditDraft,
    Predecessor,
    ProjectCard,
    ProjectLink,
)
from app.reports.repository import CardMetrics, ReportRepository
from app.reports.service import card_metrics
from app.reviews.repository import ReviewRepository
from app.revisions.repository import RevisionRepository
from app.revisions.schemas import Document
from app.revisions.service import previous_files
from app.users.models import Role
from app.users.repository import UserRepository
from app.users.router import ActorDep, current_actor
from app.users.schemas import Employee, UserRead
from app.users.service import list_developers, require_role

router = APIRouter(prefix="/projects", include_in_schema=False)
type ProjectId = Annotated[int, Path(gt=0, le=2147483647)]


def card_page(
    request: Request,
    viewer: Employee,
    card: ProjectCard,
    *,
    status: int = 200,
    message: str | None = None,
    submitted: EditDraft | None = None,
    developers: list[UserRead] | None = None,
    restorable: list[Document] | None = None,
    history: list[Entry] | None = None,
    note_id: int | None = None,
    linked: list[ProjectLink] | None = None,
    candidates: list[ProjectLink] | None = None,
    metrics: CardMetrics | None = None,
) -> Response:
    owner = viewer.id == card.owner_id and viewer.role == Role.MANAGER
    note_forms = {}
    if owner and not card.terminal:
        for entry in history or []:
            if entry.revision_id and entry.task_id is None:
                note_forms[entry.revision_id] = (entry.revision, uuid4())
    return page(
        request,
        "project.html",
        status,
        user=viewer,
        card=card,
        metrics=metrics,
        csrf=csrf_token(request.cookies[SESSION_COOKIE]),
        can_edit=owner and card.editable,
        can_withdraw=owner and card.withdrawable,
        can_repeat=owner and card.repeatable,
        can_decide=viewer.role == Role.HEAD and card.awaiting_approval,
        can_close=not card.terminal and card.may_close(viewer),
        restorable=restorable or [],
        history=history,
        linked=linked or [],
        candidates=candidates or [],
        note_forms=note_forms,
        note_id=note_id,
        upload_limit=settings.upload_limit,
        developers=developers,
        timezone=settings.timezone.key,
        now=now(),
        message=message,
        submitted=submitted,
    )


async def handle_project_conflict(
    request: Request, exc: service.ProjectConflict
) -> Response:
    return card_page(
        request,
        exc.viewer,
        exc.card,
        status=409,
        message=str(exc),
        submitted=exc.submitted,
        note_id=exc.note_id,
    )


@router.get("")
async def projects(request: Request, session: TxDep, actor: ActorDep) -> Response:
    cards = await service.list_projects(ProjectRepository(session), actor.user)
    return page(
        request,
        "projects.html",
        user=actor.user,
        cards=cards,
        form_id=uuid4() if actor.user.role == Role.MANAGER else None,
        csrf=csrf_token(request.cookies[SESSION_COOKIE]),
    )


@router.post("")
async def new_project(request: Request, session: TxDep, actor: ActorDep) -> Response:
    require_role(actor.user, Role.MANAGER)
    try:
        command = CreateProject.model_validate(await read_form(request))
    except ValidationError:
        return problem(request, 422, "Проверьте реквизиты или откройте форму заново.")
    project_id = await service.create_project(
        UserRepository(session),
        ProjectRepository(session),
        RevisionRepository(session),
        ReviewRepository(session),
        actor,
        command,
    )
    return RedirectResponse(request.url_for("project", project_id=project_id), 303)


@router.get("/{project_id}")
async def project(
    request: Request, session: SnapshotDep, project_id: ProjectId
) -> Response:
    actor = await current_actor(request, session)
    projects = ProjectRepository(session)
    card = await service.get_card(projects, actor.user, project_id)
    metrics = await card_metrics(ReportRepository(session), actor.user, card)
    linked, candidates = await service.project_links(projects, actor.user, card)
    history = await timeline(projects, RevisionRepository(session), actor.user, card)
    developers = None
    restorable = None
    if actor.user.role == Role.MANAGER and card.editable:
        developers = await list_developers(UserRepository(session), actor.user)
        restorable = await previous_files(
            RevisionRepository(session), ReviewRepository(session), card
        )
    return card_page(
        request,
        actor.user,
        card,
        developers=developers,
        restorable=restorable,
        history=history,
        linked=linked,
        candidates=candidates,
        metrics=metrics,
    )


@router.post("/{project_id}/draft")
async def save_draft(
    request: Request, session: TxDep, actor: ActorDep, project_id: ProjectId
) -> Response:
    projects = ProjectRepository(session)
    try:
        command = EditDraft.model_validate(await read_form(request))
    except ValidationError:
        card = await service.get_card(projects, actor.user, project_id)
        return card_page(
            request,
            actor.user,
            card,
            status=422,
            message="Правки не сохранены. Проверьте поля и повторите ввод.",
        )
    await service.edit_draft(
        UserRepository(session), projects, actor, project_id, command
    )
    return RedirectResponse(request.url_for("project", project_id=project_id), 303)


@router.post("/{project_id}/predecessor")
async def link_predecessor(
    request: Request, session: TxDep, actor: ActorDep, project_id: ProjectId
) -> Response:
    command = await read_command(
        request, Predecessor, "Проверьте выбранный проект и версию черновика."
    )
    await service.link_predecessor(
        UserRepository(session), ProjectRepository(session), actor, project_id, command
    )
    return RedirectResponse(request.url_for("project", project_id=project_id), 303)
