from datetime import datetime

from sqlalchemy import and_, delete, func, literal_column, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.projects.models import Project
from app.reviews.models import CycleState, Decision, ReviewCycle, ReviewTask, TaskFile
from app.reviews.schemas import AssignmentView, IssuedTask, Remark
from app.revisions.models import Revision, RevisionFile
from app.revisions.repository import document_list
from app.users.models import User


def _array(values):
    return func.coalesce(values, literal_column("'[]'::json"))


def assignment_list():
    # Одна строка на поручение, включая ссылки на исключённые загрузки.
    selected = func.json_agg(TaskFile.file_id)
    tasks = (
        select(
            ReviewTask,
            User.name.label("developer_name"),
            User.is_active.label("active"),
            _array(selected.filter(TaskFile.file_id.is_not(None))).label("file_ids"),
            _array(
                selected.filter(
                    TaskFile.file_id.is_not(None), RevisionFile.file_id.is_(None)
                )
            ).label("missing"),
        )
        .join(User, User.id == ReviewTask.developer_id)
        .outerjoin(TaskFile, TaskFile.task_id == ReviewTask.id)
        .outerjoin(
            RevisionFile,
            and_(
                RevisionFile.revision_id == ReviewCycle.revision_id,
                RevisionFile.file_id == TaskFile.file_id,
            ),
        )
        .where(ReviewTask.cycle_id == ReviewCycle.id)
        .correlate(ReviewCycle)
        .group_by(ReviewTask.id, User.id)
        .order_by(ReviewTask.id)
        .subquery()
    )
    return (
        select(_array(func.json_agg(tasks.table_valued())))
        .scalar_subquery()
        .label("tasks")
    )


class ReviewRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create_draft(self, project_id: int, revision_id: int) -> int:
        cycle = ReviewCycle(
            project_id=project_id, revision_id=revision_id, state=CycleState.DRAFT.value
        )
        self._session.add(cycle)
        await self._session.flush()
        return cycle.id

    async def task(self, cycle_id: int, task_id: int) -> ReviewTask | None:
        return await self._session.scalar(
            select(ReviewTask)
            .where(ReviewTask.cycle_id == cycle_id, ReviewTask.id == task_id)
            .execution_options(populate_existing=True)
        )

    async def save_task(self, task: ReviewTask, file_ids: list[int] | None) -> int:
        new = task.id is None
        self._session.add(task)
        await self._session.flush()
        if file_ids is not None:
            if not new:
                await self._session.execute(
                    delete(TaskFile).where(TaskFile.task_id == task.id)
                )
            self._session.add_all(
                TaskFile(task_id=task.id, file_id=id_) for id_ in file_ids
            )
            await self._session.flush()
        return task.id

    async def remove_task(self, task: ReviewTask) -> None:
        await self._session.execute(delete(TaskFile).where(TaskFile.task_id == task.id))
        await self._session.delete(task)

    async def last_launch(self, project_id: int) -> ReviewCycle | None:
        return await self._session.scalar(
            select(ReviewCycle)
            .where(
                ReviewCycle.project_id == project_id,
                ReviewCycle.started_at.is_not(None),
            )
            .order_by(ReviewCycle.number.desc())
            .limit(1)
            .execution_options(populate_existing=True)
        )

    async def developer_ids(self, cycle_id: int) -> set[int]:
        return set(
            await self._session.scalars(
                select(ReviewTask.developer_id).where(ReviewTask.cycle_id == cycle_id)
            )
        )

    async def rebind(self, cycle_id: int, revision_id: int) -> None:
        await self._session.execute(
            update(ReviewCycle)
            .where(ReviewCycle.id == cycle_id)
            .values(revision_id=revision_id)
        )
        await self._session.flush()

    async def start(self, cycle_id: int, number: int, at: datetime) -> None:
        await self._session.execute(
            update(ReviewCycle)
            .where(ReviewCycle.id == cycle_id)
            .values(state=CycleState.TECHNICAL.value, number=number, started_at=at)
        )

    async def issued(
        self, developer_id: int, task_id: int | None = None
    ) -> list[IssuedTask]:
        selected = (
            select(_array(func.json_agg(TaskFile.file_id)))
            .where(TaskFile.task_id == ReviewTask.id)
            .correlate(ReviewTask)
            .scalar_subquery()
        )
        statement = (
            select(
                ReviewTask.id,
                ReviewTask.instruction,
                ReviewTask.due_at,
                ReviewTask.decision,
                ReviewTask.answer_text,
                ReviewTask.answered_at,
                ReviewTask.revoked_at,
                ReviewCycle.number.label("cycle_number"),
                ReviewCycle.started_at,
                Revision.id.label("revision_id"),
                Revision.number.label("revision_number"),
                Project.id.label("project_id"),
                Project.name.label("project_name"),
                Project.customer_name,
                selected.label("file_ids"),
            )
            .select_from(ReviewTask)
            .join(ReviewCycle, ReviewCycle.id == ReviewTask.cycle_id)
            .join(Revision, Revision.id == ReviewCycle.revision_id)
            .join(Project, Project.id == ReviewCycle.project_id)
            .where(
                ReviewTask.developer_id == developer_id,
                ReviewCycle.started_at.is_not(None),
            )
            .order_by(
                ReviewTask.answered_at.is_(None).desc(),
                ReviewTask.revoked_at.is_(None).desc(),
                ReviewCycle.started_at.desc(),
                ReviewTask.id.desc(),
            )
        )
        if task_id is not None:
            statement = statement.add_columns(document_list(Revision.id)).where(
                ReviewTask.id == task_id
            )
        rows = await self._session.execute(statement)
        return [IssuedTask.model_validate(row) for row in rows.mappings()]

    async def assigned_project(self, task_id: int, developer_id: int) -> int | None:
        return await self._session.scalar(
            select(ReviewCycle.project_id)
            .join(ReviewTask, ReviewTask.cycle_id == ReviewCycle.id)
            .where(
                ReviewTask.id == task_id,
                ReviewTask.developer_id == developer_id,
                ReviewCycle.started_at.is_not(None),
            )
        )

    async def issued_task(
        self, project_id: int, task_id: int, developer_id: int
    ) -> tuple[ReviewTask, ReviewCycle] | None:
        row = (
            await self._session.execute(
                select(ReviewTask, ReviewCycle)
                .join(ReviewCycle, ReviewCycle.id == ReviewTask.cycle_id)
                .where(
                    ReviewCycle.project_id == project_id,
                    ReviewCycle.started_at.is_not(None),
                    ReviewTask.id == task_id,
                    ReviewTask.developer_id == developer_id,
                )
                .execution_options(populate_existing=True)
            )
        ).one_or_none()
        return (row[0], row[1]) if row else None

    async def record_answer(
        self, task: ReviewTask, decision: Decision, body: str | None, at: datetime
    ) -> None:
        task.decision = decision.value
        task.answer_text = body
        task.answered_at = at
        await self._session.flush()

    async def pending(self, cycle_id: int) -> bool:
        query = select(ReviewTask.id).where(
            ReviewTask.cycle_id == cycle_id,
            ReviewTask.revoked_at.is_(None),
            ReviewTask.answered_at.is_(None),
        )
        return bool(await self._session.scalar(select(query.exists())))

    async def revoke_pending(self, cycle_id: int, at: datetime) -> None:
        await self._session.execute(
            update(ReviewTask)
            .where(
                ReviewTask.cycle_id == cycle_id,
                ReviewTask.revoked_at.is_(None),
                ReviewTask.answered_at.is_(None),
            )
            .values(revoked_at=at)
        )

    async def submit(self, cycle: ReviewCycle, at: datetime) -> None:
        cycle.state = CycleState.APPROVAL.value
        cycle.submitted_at = at
        await self._session.flush()

    async def project_id(self, cycle_id: int) -> int | None:
        return await self._session.scalar(
            select(ReviewCycle.project_id).where(ReviewCycle.id == cycle_id)
        )

    async def cycle(self, project_id: int, cycle_id: int) -> ReviewCycle:
        result = await self._session.scalars(
            select(ReviewCycle)
            .where(ReviewCycle.project_id == project_id, ReviewCycle.id == cycle_id)
            .execution_options(populate_existing=True)
        )
        return result.one()

    async def copy_assignments(
        self, cycle_id: int, previous: list[AssignmentView]
    ) -> None:
        tasks = [
            ReviewTask(
                cycle_id=cycle_id,
                developer_id=item.developer_id,
                instruction=item.instruction,
            )
            for item in previous
        ]
        self._session.add_all(tasks)
        await self._session.flush()
        self._session.add_all(
            TaskFile(task_id=task.id, file_id=file_id)
            for task, original in zip(tasks, previous, strict=True)
            for file_id in original.file_ids
        )

    async def remarks(self, developer_id: int, project_id: int) -> list[Remark]:
        # Повторное использование редакции само по себе границу не сдвигает.
        boundary = (
            select(func.max(ReviewCycle.number))
            .join(ReviewTask, ReviewTask.cycle_id == ReviewCycle.id)
            .where(
                ReviewCycle.project_id == project_id,
                ReviewCycle.started_at.is_not(None),
                ReviewTask.developer_id == developer_id,
            )
            .correlate(None)
            .scalar_subquery()
        )
        query = (
            select(
                ReviewCycle.number.label("cycle_number"),
                Revision.number.label("revision_number"),
                User.name.label("author"),
                ReviewTask.decision,
                ReviewTask.answer_text,
                ReviewTask.answered_at,
                ReviewTask.revoked_at.is_not(None).label("late"),
            )
            .select_from(ReviewCycle)
            .join(Revision, Revision.id == ReviewCycle.revision_id)
            .join(ReviewTask, ReviewTask.cycle_id == ReviewCycle.id)
            .join(User, User.id == ReviewTask.developer_id)
            .where(
                ReviewCycle.project_id == project_id,
                ReviewCycle.finished_at.is_not(None),
                ReviewCycle.number <= boundary,
                ReviewTask.answer_text.is_not(None),
            )
            .order_by(ReviewTask.answered_at, ReviewCycle.number, ReviewTask.id)
        )
        return [
            Remark.model_validate(r)
            for r in (await self._session.execute(query)).mappings()
        ]
