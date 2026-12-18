"""Хронология из фактических дат, доступная владельцу и руководителю."""

from dataclasses import dataclass
from datetime import datetime, timedelta

from app.core.errors import NotFound
from app.projects.repository import ProjectRepository
from app.projects.schemas import HistoryCycle, ProjectCard
from app.reviews.models import CycleState, Decision
from app.revisions.repository import RevisionRepository
from app.revisions.schemas import Document
from app.users.models import Role
from app.users.schemas import Employee


@dataclass
class Entry:
    at: datetime
    title: str
    author: str | None = None
    body: str | None = None
    cycle: int | None = None
    revision: int | None = None
    task_id: int | None = None
    note_id: int | None = None
    revision_id: int | None = None
    files: list[Document] | None = None
    due_at: datetime | None = None
    technical_time: timedelta | None = None
    approval_time: timedelta | None = None
    late: bool = False


def _events(cycle: HistoryCycle, owner: str) -> list[Entry]:
    # При равных датах сохраняем порядок связанных действий и ID поручений.
    def event(at, title, author=None, body=None, **details):
        return Entry(
            at, title, author, body, cycle.number, cycle.revision_number, **details
        )

    result = [
        event(
            cycle.started_at,
            "Начата техническая проверка",
            owner,
            revision_id=cycle.revision_id,
            files=cycle.files,
        )
    ]
    for task in cycle.tasks:
        selected = [f for f in cycle.files if f.id in task.file_ids]
        result.append(
            event(
                cycle.started_at,
                "Выдано поручение",
                task.developer_label,
                task.instruction,
                task_id=task.id,
                due_at=task.due_at,
                revision_id=cycle.revision_id,
                files=selected,
            )
        )
    for task in sorted(
        cycle.tasks, key=lambda t: (t.decision == Decision.RETURN, t.id)
    ):
        if task.effective:
            title = (
                "Согласовано"
                if task.decision == Decision.AGREE
                else "Технический возврат"
            )
            result.append(
                event(
                    task.answered_at,
                    title,
                    task.developer_label,
                    task.answer_text,
                    task_id=task.id,
                )
            )
    if cycle.submitted_at:
        result.append(event(cycle.submitted_at, "Передано на утверждение"))
    if cycle.finished_at:
        title = {
            CycleState.WITHDRAWN: "Проверка отозвана",
            CycleState.APPROVED: "Комплект утверждён",
            CycleState.RETURNED_BY_HEAD: "Возврат руководителя",
            CycleState.RETURNED_BY_DEVELOPER: "Проверка завершена возвратом разработчика",
            CycleState.STOPPED: "Проверка остановлена",
        }[cycle.state]
        technical_end = cycle.submitted_at or cycle.finished_at
        result.append(
            event(
                cycle.finished_at,
                title,
                cycle.actor,
                cycle.resolution,
                technical_time=technical_end - cycle.started_at,
                approval_time=cycle.finished_at - cycle.submitted_at
                if cycle.submitted_at
                else None,
            )
        )
    for task in cycle.tasks:
        if task.revoked_at:
            result.append(
                event(
                    task.revoked_at,
                    "Поручение отозвано",
                    task.developer_label,
                    task_id=task.id,
                )
            )
        if task.late:
            title = (
                "Запоздалый ответ · согласие"
                if task.decision == Decision.AGREE
                else "Запоздалый ответ · возврат"
            )
            result.append(
                event(
                    task.answered_at,
                    title,
                    task.developer_label,
                    task.answer_text,
                    task_id=task.id,
                    late=True,
                )
            )
    return result


async def timeline(
    projects: ProjectRepository,
    revisions: RevisionRepository,
    viewer: Employee,
    card: ProjectCard,
) -> list[Entry]:
    if viewer.role != Role.HEAD and (
        viewer.role != Role.MANAGER or viewer.id != card.owner_id
    ):
        raise NotFound
    entries = []
    for cycle in await projects.history(card.id):
        entries.extend(_events(cycle, card.owner_name))
    for note in await revisions.notes(card.id):
        entries.append(
            Entry(
                note.created_at,
                "Внутренняя заметка",
                note.author,
                note.body,
                revision=note.revision_number,
                note_id=note.id,
            )
        )
    if card.closed_at:
        entries.append(
            Entry(
                card.closed_at, "Проект закрыт", card.closed_by_name, card.close_reason
            )
        )
    # При совпадении времени запоздалый ответ следует за отзывом и закрытием.
    return sorted(entries, key=lambda e: (e.at, e.late))
