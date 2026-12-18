from typing import Annotated

from fastapi import APIRouter, Path, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import InvalidAction
from app.core.time import now
from app.core.web import SESSION_COOKIE, csrf_token, page, read_command, read_form
from app.db.session import SnapshotDep, TxDep
from app.projects.repository import ProjectRepository
from app.projects.schemas import Assignment, DraftAction, EditDraft
from app.reviews import service
from app.reviews.repository import ReviewRepository
from app.reviews.schemas import Answer, CloseProject, HeadDecision, Reason
from app.revisions.repository import RevisionRepository
from app.users.repository import UserRepository
from app.users.router import ActorDep, current_actor
from app.users.service import Actor

router = APIRouter(include_in_schema=False)
type Id = Annotated[int, Path(gt=0, le=2147483647)]


def back_to_project(request: Request, project_id: int) -> RedirectResponse:
    return RedirectResponse(request.url_for("project", project_id=project_id), 303)


async def _assign(
    request: Request,
    session: AsyncSession,
    actor: Actor,
    project_id: int,
    task_id: int | None,
) -> Response:
    data = await read_form(request, multiple="file_ids")
    if data.get("selection") == "":
        data.pop("selection")
    try:
        command = Assignment.model_validate(data)
    except ValidationError:
        raise InvalidAction(
            "Проверьте исполнителя, срок и выделенные документы."
        ) from None
    await service.assign(
        UserRepository(session),
        ProjectRepository(session),
        ReviewRepository(session),
        actor,
        project_id,
        command,
        task_id,
    )
    return back_to_project(request, project_id)


@router.post("/projects/{project_id}/draft/tasks")
async def add_task(
    request: Request, session: TxDep, actor: ActorDep, project_id: Id
) -> Response:
    return await _assign(request, session, actor, project_id, None)


@router.post("/projects/{project_id}/draft/tasks/{task_id}")
async def edit_task(
    request: Request, session: TxDep, actor: ActorDep, project_id: Id, task_id: Id
) -> Response:
    return await _assign(request, session, actor, project_id, task_id)


async def _guard(request: Request) -> DraftAction:
    return await read_command(
        request, DraftAction, "Проверьте версию черновика. Откройте карточку заново."
    )


@router.post("/projects/{project_id}/draft/tasks/{task_id}/remove")
async def remove_task(
    request: Request, session: TxDep, actor: ActorDep, project_id: Id, task_id: Id
) -> Response:
    await service.remove_task(
        UserRepository(session),
        ProjectRepository(session),
        ReviewRepository(session),
        actor,
        project_id,
        await _guard(request),
        task_id,
    )
    return back_to_project(request, project_id)


@router.post("/projects/{project_id}/draft/start")
async def start_review(
    request: Request, session: TxDep, actor: ActorDep, project_id: Id
) -> Response:
    await service.start_review(
        UserRepository(session),
        ProjectRepository(session),
        ReviewRepository(session),
        RevisionRepository(session),
        actor,
        project_id,
        await read_command(
            request, EditDraft, "Проверьте реквизиты и версию черновика."
        ),
    )
    return back_to_project(request, project_id)


@router.get("/tasks")
async def tasks(request: Request, session: TxDep, actor: ActorDep) -> Response:
    items = await service.my_tasks(ReviewRepository(session), actor.user)
    return page(
        request,
        "tasks.html",
        tasks=items,
        user=actor.user,
        now=now(),
        csrf=csrf_token(request.cookies[SESSION_COOKIE]),
    )


@router.get("/tasks/{task_id}")
async def task(request: Request, session: SnapshotDep, task_id: Id) -> Response:
    actor = await current_actor(request, session)
    item = await service.get_task(ReviewRepository(session), actor.user, task_id)
    return page(
        request,
        "task.html",
        task=item,
        user=actor.user,
        now=now(),
        csrf=csrf_token(request.cookies[SESSION_COOKIE]),
    )


@router.post("/tasks/{task_id}/answer")
async def answer(
    request: Request, session: TxDep, actor: ActorDep, task_id: Id
) -> Response:
    command = await read_command(
        request, Answer, "Выберите решение. Для возврата нужна причина."
    )
    saved_id = await service.answer(
        UserRepository(session),
        ProjectRepository(session),
        ReviewRepository(session),
        actor,
        task_id,
        command,
    )
    return RedirectResponse(request.url_for("task", task_id=saved_id), 303)


@router.get("/approvals")
async def approvals(request: Request, session: TxDep, actor: ActorDep) -> Response:
    cards = await service.approval_queue(ProjectRepository(session), actor.user)
    return page(
        request,
        "approvals.html",
        user=actor.user,
        cards=cards,
        csrf=csrf_token(request.cookies[SESSION_COOKIE]),
    )


@router.post("/cycles/{cycle_id}/decide")
async def decide(
    request: Request, session: TxDep, actor: ActorDep, cycle_id: Id
) -> Response:
    command = await read_command(
        request, HeadDecision, "Выберите решение. Для возврата нужна причина."
    )
    pid = await service.decide(
        UserRepository(session),
        ProjectRepository(session),
        ReviewRepository(session),
        RevisionRepository(session),
        actor,
        cycle_id,
        command,
    )
    return back_to_project(request, pid)


@router.post("/cycles/{cycle_id}/withdraw")
async def withdraw(
    request: Request, session: TxDep, actor: ActorDep, cycle_id: Id
) -> Response:
    command = await read_command(request, Reason, "Укажите причину отзыва.")
    pid = await service.withdraw(
        UserRepository(session),
        ProjectRepository(session),
        ReviewRepository(session),
        actor,
        cycle_id,
        command,
    )
    return back_to_project(request, pid)


@router.post("/cycles/{cycle_id}/repeat")
async def repeat(
    request: Request, session: TxDep, actor: ActorDep, cycle_id: Id
) -> Response:
    if await read_form(request):
        raise InvalidAction("Лишние поля при повторной подготовке.")
    pid = await service.repeat(
        UserRepository(session),
        ProjectRepository(session),
        ReviewRepository(session),
        RevisionRepository(session),
        actor,
        cycle_id,
    )
    return back_to_project(request, pid)


@router.post("/projects/{project_id}/close")
async def close_project(
    request: Request, session: TxDep, actor: ActorDep, project_id: Id
) -> Response:
    command = await read_command(
        request, CloseProject, "Укажите причину и проверьте данные карточки."
    )
    await service.close_project(
        UserRepository(session),
        ProjectRepository(session),
        ReviewRepository(session),
        actor,
        project_id,
        command,
    )
    return back_to_project(request, project_id)
