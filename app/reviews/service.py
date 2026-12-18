import asyncio
from datetime import datetime

from app.core.errors import AccessDenied, ConflictError, InvalidAction, NotFound
from app.core.time import Clock, now
from app.files import storage
from app.projects.models import Project
from app.projects.repository import ProjectRepository
from app.projects.schemas import Assignment, DraftAction, EditDraft, ProjectCard
from app.projects.service import (
    ProjectConflict,
    check_draft,
    get_card,
    lock_draft,
    lock_owned_card,
)
from app.reviews.models import CycleState, Decision, ReviewCycle, ReviewTask
from app.reviews.repository import ReviewRepository
from app.reviews.schemas import Answer, CloseProject, HeadDecision, IssuedTask, Reason
from app.revisions.models import DocumentKind
from app.revisions.repository import RevisionRepository
from app.users.models import Role
from app.users.repository import UserRepository
from app.users.schemas import Employee
from app.users.service import Actor, lock_actor, lock_participants, require_role


def _developer(people: dict[int, Employee], user_id: int) -> bool:
    person = people.get(user_id)
    return bool(person and person.role == Role.DEVELOPER and person.is_active)


async def assign(
    users: UserRepository,
    projects: ProjectRepository,
    reviews: ReviewRepository,
    actor: Actor,
    project_id: int,
    command: Assignment,
    task_id: int | None = None,
) -> int:
    project, card = await lock_owned_card(projects, actor, project_id)
    people = await lock_participants(users, actor, {command.developer_id})
    viewer = people[actor.user.id]
    check_draft(card, viewer, command)
    if task_id is None:
        task = ReviewTask(cycle_id=card.cycle_id)
    else:
        task = await reviews.task(card.cycle_id, task_id)
        if task is None:
            raise NotFound
    if not _developer(people, command.developer_id):
        raise InvalidAction("Выберите действующего разработчика.")
    if any(
        t.developer_id == command.developer_id and t.id != task_id for t in card.tasks
    ):
        raise ProjectConflict(
            "У сотрудника уже есть поручение. Дополните его инструкцию.", card, viewer
        )
    if not set(command.file_ids) <= {f.id for f in card.files}:
        raise InvalidAction("Выделить можно только документы из этого комплекта.")
    task.developer_id = command.developer_id
    if "instruction" in command.model_fields_set:
        task.instruction = command.instruction
    if "due_at" in command.model_fields_set:
        task.due_at = command.due_at
    selection = None if command.selection is None else command.file_ids
    project.draft_version += 1
    return await reviews.save_task(task, selection)


async def remove_task(
    users: UserRepository,
    projects: ProjectRepository,
    reviews: ReviewRepository,
    actor: Actor,
    project_id: int,
    command: DraftAction,
    task_id: int,
) -> None:
    project, card = await lock_draft(users, projects, actor, project_id, command)
    task = await reviews.task(card.cycle_id, task_id)
    if task is None:
        raise NotFound
    await reviews.remove_task(task)
    project.draft_version += 1


def _check_ready(
    card: ProjectCard, people: dict[int, Employee], previous: set[int]
) -> None:
    issues = []
    if not (
        card.name
        and card.name.strip()
        and card.customer_name
        and card.customer_name.strip()
    ):
        issues.append("Заполните название проекта и заказчика.")
    if sum(f.document_kind == DocumentKind.CONTRACT for f in card.files) != 1:
        issues.append("Добавьте основной договор.")
    if not card.tasks:
        issues.append("Назначьте хотя бы одного разработчика.")
    assigned = {t.developer_id for t in card.tasks}
    for task in card.tasks:
        if not _developer(people, task.developer_id):
            issues.append(f"Замените исполнителя в поручении № {task.id}.")
        if not task.instruction or not task.instruction.strip():
            issues.append(f"Заполните инструкцию в поручении № {task.id}.")
        if task.missing:
            issues.append(f"Обновите выбор файлов в поручении № {task.id}.")
    if len(assigned) < len(previous) or any(
        _developer(people, d) for d in previous - assigned
    ):
        issues.append(
            "Сохраните действующих проверяющих предыдущей попытки и замените каждого отключённого."
        )
    if issues:
        raise InvalidAction(" ".join(issues))


async def _check_bundle(revisions: RevisionRepository, revision_id: int) -> None:
    objects = await revisions.objects(revision_id)
    await asyncio.to_thread(
        storage.check_available,
        [(obj.storage_key, obj.byte_size, obj.sha256) for obj in objects],
    )


async def start_review(
    users: UserRepository,
    projects: ProjectRepository,
    reviews: ReviewRepository,
    revisions: RevisionRepository,
    actor: Actor,
    project_id: int,
    command: EditDraft,
    *,
    clock: Clock = now,
) -> int:
    _, card = await lock_owned_card(projects, actor, project_id)
    last = await reviews.last_launch(project_id)
    previous = await reviews.developer_ids(last.id) if last else set()
    people = await lock_participants(
        users, actor, previous | {t.developer_id for t in card.tasks}
    )
    check_draft(card, people[actor.user.id], command)
    # Первичная форма передаёт видимые реквизиты. Запуск сам их не сохраняет.
    if any(
        getattr(command, key) != getattr(card, key)
        for key in command.model_fields_set & {"name", "customer_name"}
    ):
        raise ProjectConflict(
            "Сохраните изменения реквизитов перед отправкой на проверку.",
            card,
            people[actor.user.id],
            command,
        )
    _check_ready(card, people, previous)
    await _check_bundle(revisions, card.revision_id)
    composition = {(f.id, f.document_kind.value) for f in card.files}
    reuse = last is not None and composition == await revisions.composition(
        last.revision_id
    )
    at = clock()
    if reuse:
        # Сначала освобождаем временную редакцию. Поручения остаются в своём цикле.
        await reviews.rebind(card.cycle_id, last.revision_id)
        await revisions.discard_copy(card.revision_id)
    else:
        await revisions.fix(project_id, card.revision_id, at)
    await reviews.start(card.cycle_id, last.number + 1 if last else 1, at)
    return card.cycle_id


async def my_tasks(reviews: ReviewRepository, viewer: Employee) -> list[IssuedTask]:
    require_role(viewer, Role.DEVELOPER)
    return await reviews.issued(viewer.id)


async def get_task(
    reviews: ReviewRepository, viewer: Employee, task_id: int
) -> IssuedTask:
    if viewer.role != Role.DEVELOPER:
        raise NotFound
    tasks = await reviews.issued(viewer.id, task_id)
    if not tasks:
        raise NotFound
    item = tasks[0]
    item.remarks = await reviews.remarks(viewer.id, item.project_id)
    return item


def finish_cycle(
    cycle: ReviewCycle,
    state: CycleState,
    at: datetime,
    *,
    actor_id: int | None = None,
    resolution: str | None = None,
) -> None:
    cycle.state = state.value
    cycle.finished_at = at
    cycle.actor_id = actor_id
    cycle.resolution = resolution


async def answer(
    users: UserRepository,
    projects: ProjectRepository,
    reviews: ReviewRepository,
    actor: Actor,
    task_id: int,
    command: Answer,
    *,
    clock: Clock = now,
) -> int:
    if actor.user.role != Role.DEVELOPER:
        raise NotFound
    pid = await reviews.assigned_project(task_id, actor.user.id)
    if pid is None:
        raise NotFound
    project = await projects.lock(pid)
    pair = await reviews.issued_task(pid, task_id, actor.user.id)
    viewer = await lock_actor(users, actor)
    if not project or not pair or viewer.role != Role.DEVELOPER:
        raise NotFound
    task, cycle = pair
    if task.answered_at is not None:
        if (
            task.decision == command.decision
            and task.answer_text == command.answer_text
        ):
            return task.id
        raise ConflictError("Ответ уже сохранён. Изменить его нельзя.")
    # Отозванное поручение может получить только исторический ответ, даже в старом цикле.
    revoked = task.revoked_at is not None
    if not revoked and (
        project.closed_at is not None or cycle.state != CycleState.TECHNICAL
    ):
        raise ConflictError("Техническая проверка уже завершена.")
    at = clock()
    await reviews.record_answer(task, command.decision, command.answer_text, at)
    if not revoked:
        if command.decision == Decision.RETURN:
            finish_cycle(cycle, CycleState.RETURNED_BY_DEVELOPER, at)
            await reviews.revoke_pending(cycle.id, at)
        elif not await reviews.pending(cycle.id):
            await reviews.submit(cycle, at)
    return task.id


async def approval_queue(
    projects: ProjectRepository, viewer: Employee
) -> list[ProjectCard]:
    require_role(viewer, Role.HEAD)
    return await projects.cards(owner_id=None, approvals=True)


def changed(card: ProjectCard, viewer: Employee) -> ProjectConflict:
    return ProjectConflict(
        "Этап или версия изменились. Проверьте текущее состояние карточки.",
        card,
        viewer,
    )


async def _lock_cycle(
    users: UserRepository,
    projects: ProjectRepository,
    reviews: ReviewRepository,
    actor: Actor,
    cycle_id: int,
    role: Role,
) -> tuple[Project, ProjectCard]:
    if actor.user.role == Role.DEVELOPER:
        raise NotFound
    require_role(actor.user, role)
    pid = await reviews.project_id(cycle_id)
    if pid is None:
        raise NotFound
    project = await projects.lock(pid, actor.user.id if role == Role.MANAGER else None)
    if project is None:
        raise NotFound
    viewer = await lock_actor(users, actor)
    require_role(viewer, role)
    card = await get_card(projects, viewer, pid)
    if card.cycle_id != cycle_id or card.terminal:
        raise changed(card, viewer)
    return project, card


async def decide(
    users: UserRepository,
    projects: ProjectRepository,
    reviews: ReviewRepository,
    revisions: RevisionRepository,
    actor: Actor,
    cycle_id: int,
    command: HeadDecision,
    *,
    clock: Clock = now,
) -> int:
    project, card = await _lock_cycle(
        users, projects, reviews, actor, cycle_id, Role.HEAD
    )
    if not card.awaiting_approval:
        raise changed(card, actor.user)
    if command.decision == "approve":
        await _check_bundle(revisions, card.revision_id)
    cycle = await reviews.cycle(project.id, cycle_id)
    state = (
        CycleState.APPROVED
        if command.decision == "approve"
        else CycleState.RETURNED_BY_HEAD
    )
    finish_cycle(
        cycle, state, clock(), actor_id=actor.user.id, resolution=command.resolution
    )
    return project.id


async def withdraw(
    users: UserRepository,
    projects: ProjectRepository,
    reviews: ReviewRepository,
    actor: Actor,
    cycle_id: int,
    command: Reason,
    *,
    clock: Clock = now,
) -> int:
    project, card = await _lock_cycle(
        users, projects, reviews, actor, cycle_id, Role.MANAGER
    )
    if not card.withdrawable:
        raise changed(card, actor.user)
    cycle = await reviews.cycle(project.id, cycle_id)
    at = clock()
    finish_cycle(
        cycle,
        CycleState.WITHDRAWN,
        at,
        actor_id=actor.user.id,
        resolution=command.reason,
    )
    await reviews.revoke_pending(cycle.id, at)
    return project.id


async def repeat(
    users: UserRepository,
    projects: ProjectRepository,
    reviews: ReviewRepository,
    revisions: RevisionRepository,
    actor: Actor,
    cycle_id: int,
) -> int:
    project, card = await _lock_cycle(
        users, projects, reviews, actor, cycle_id, Role.MANAGER
    )
    if not card.repeatable:
        raise changed(card, actor.user)
    revision_id = await revisions.create_draft(project.id)
    await revisions.copy_files(revision_id, card.files)
    draft_id = await reviews.create_draft(project.id, revision_id)
    await reviews.copy_assignments(draft_id, card.tasks)
    project.draft_version += 1
    return project.id


async def close_project(
    users: UserRepository,
    projects: ProjectRepository,
    reviews: ReviewRepository,
    actor: Actor,
    project_id: int,
    command: CloseProject,
    *,
    clock: Clock = now,
) -> None:
    if actor.user.role == Role.DEVELOPER:
        raise NotFound
    project = await projects.lock(
        project_id, actor.user.id if actor.user.role == Role.MANAGER else None
    )
    if project is None:
        raise NotFound
    people = await lock_participants(users, actor, {project.owner_id})
    viewer = people[actor.user.id]
    card = await get_card(projects, viewer, project.id)
    if not card.may_close(viewer):
        raise AccessDenied
    if (
        card.terminal
        or command.cycle_id != card.cycle_id
        or command.expected_state != card.state
        or command.draft_version != (card.draft_version if card.editable else None)
    ):
        raise changed(card, viewer)
    cycle = await reviews.cycle(project.id, card.cycle_id)
    at = clock()
    project.closed_by_id = viewer.id
    project.close_reason = command.reason
    project.closed_at = at
    # В промежутке между попытками сохраняем прежний исход.
    if cycle.finished_at is None:
        finish_cycle(cycle, CycleState.STOPPED, at)
        if cycle.started_at is not None:
            await reviews.revoke_pending(cycle.id, at)
