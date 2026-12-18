from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.projects.models import Project
from app.projects.schemas import CreateProject, HistoryCycle, ProjectCard, ProjectLink
from app.reviews.models import CycleState, ReviewCycle
from app.reviews.repository import assignment_list
from app.revisions.models import Revision
from app.revisions.repository import document_list
from app.users.models import User


class ProjectRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(self, owner_id: int, command: CreateProject) -> int | None:
        statement = (
            insert(Project)
            .values(owner_id=owner_id, **command.model_dump())
            .on_conflict_do_nothing(index_elements=[Project.owner_id, Project.form_id])
            .returning(Project.id)
        )
        return await self._session.scalar(statement)

    async def by_form(self, owner_id: int, form_id: UUID) -> int | None:
        return await self._session.scalar(
            select(Project.id).where(
                Project.owner_id == owner_id, Project.form_id == form_id
            )
        )

    async def lock(
        self, project_id: int, owner_id: int | None = None
    ) -> Project | None:
        query = select(Project).where(Project.id == project_id)
        if owner_id is not None:
            query = query.where(Project.owner_id == owner_id)
        return await self._session.scalar(
            query.with_for_update().execution_options(populate_existing=True)
        )

    async def cards(
        self,
        *,
        owner_id: int | None,
        project_id: int | None = None,
        approvals: bool = False,
    ) -> list[ProjectCard]:
        # Одна выборка и для списка, и для снимка карточки после ожидания блокировки.
        cycles = (
            select(ReviewCycle.id)
            .where(ReviewCycle.project_id == Project.id)
            .correlate(Project)
        )
        current = (
            cycles.order_by(
                (ReviewCycle.state == CycleState.APPROVED).desc(),
                ReviewCycle.finished_at.is_(None).desc(),
                (ReviewCycle.state == CycleState.STOPPED).desc(),
                ReviewCycle.number.desc().nulls_last(),
            )
            .limit(1)
            .scalar_subquery()
        )
        closer = aliased(User)
        launched = cycles.where(ReviewCycle.started_at.is_not(None)).exists()
        statement = (
            select(
                Project.id,
                Project.owner_id,
                User.name.label("owner_name"),
                User.is_active.label("owner_active"),
                Project.predecessor_id.is_not(None).label("has_predecessor"),
                closer.name.label("closed_by_name"),
                Project.closed_at,
                Project.close_reason,
                ReviewCycle.resolution,
                Project.name,
                Project.customer_name,
                Project.draft_version,
                Project.closed_at.is_not(None).label("closed"),
                ReviewCycle.id.label("cycle_id"),
                ReviewCycle.number.label("cycle_number"),
                ReviewCycle.state,
                Revision.id.label("revision_id"),
                Revision.number.label("revision_number"),
                launched.label("started"),
                Revision.fixed_at.is_not(None).label("fixed"),
            )
            .select_from(Project)
            .join(User, User.id == Project.owner_id)
            .outerjoin(closer, closer.id == Project.closed_by_id)
            .join(ReviewCycle, ReviewCycle.id == current)
            .join(Revision, Revision.id == ReviewCycle.revision_id)
            .order_by(Project.id.desc())
        )
        if owner_id is not None:
            statement = statement.where(Project.owner_id == owner_id)
        if approvals:
            statement = (
                statement.where(
                    Project.closed_at.is_(None),
                    ReviewCycle.state == CycleState.APPROVAL,
                )
                .order_by(None)
                .order_by(ReviewCycle.submitted_at, Project.id)
            )
        if project_id is not None:
            statement = statement.where(Project.id == project_id)
        if approvals or project_id is not None:
            statement = statement.add_columns(
                document_list(Revision.id), assignment_list()
            )
        rows = await self._session.execute(statement)
        return [ProjectCard.model_validate(row) for row in rows.mappings()]

    async def lock_pair(
        self, project_id: int, previous_id: int, owner_id: int | None
    ) -> dict[int, Project]:
        query = select(Project).where(Project.id.in_([project_id, previous_id]))
        if owner_id is not None:
            query = query.where(Project.owner_id == owner_id)
        rows = await self._session.scalars(
            query.order_by(Project.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return {p.id: p for p in rows}

    async def linked(self, project_id: int, owner_id: int | None) -> list[ProjectLink]:
        previous = aliased(Project)
        query = (
            select(Project.id, Project.name)
            .where(
                or_(
                    Project.predecessor_id == project_id,
                    Project.id
                    == select(previous.predecessor_id)
                    .where(previous.id == project_id)
                    .scalar_subquery(),
                )
            )
            .order_by(Project.id)
        )
        if owner_id is not None:
            query = query.where(Project.owner_id == owner_id)
        return [
            ProjectLink.model_validate(row)
            for row in (await self._session.execute(query)).mappings()
        ]

    async def candidates(
        self, card: ProjectCard, *, cross_owner: bool
    ) -> list[ProjectLink]:
        approved = (
            select(ReviewCycle.id)
            .where(
                ReviewCycle.project_id == Project.id,
                ReviewCycle.state == CycleState.APPROVED,
            )
            .exists()
        )
        query = (
            select(Project.id, Project.name)
            .where(
                Project.id < card.id,
                or_(Project.closed_at.is_not(None), approved),
                Project.owner_id != card.owner_id
                if cross_owner
                else Project.owner_id == card.owner_id,
            )
            .order_by(Project.id.desc())
        )
        return [
            ProjectLink.model_validate(row)
            for row in (await self._session.execute(query)).mappings()
        ]

    async def history(self, project_id: int) -> list[HistoryCycle]:
        rows = await self._session.execute(
            select(
                ReviewCycle.id,
                ReviewCycle.number,
                ReviewCycle.revision_id,
                ReviewCycle.state,
                ReviewCycle.started_at,
                ReviewCycle.submitted_at,
                ReviewCycle.finished_at,
                ReviewCycle.resolution,
                User.name.label("actor"),
                Revision.number.label("revision_number"),
                document_list(Revision.id),
                assignment_list(),
            )
            .select_from(ReviewCycle)
            .join(Revision, Revision.id == ReviewCycle.revision_id)
            .outerjoin(User, User.id == ReviewCycle.actor_id)
            .where(
                ReviewCycle.project_id == project_id,
                ReviewCycle.started_at.is_not(None),
            )
            .order_by(ReviewCycle.number)
        )
        return [HistoryCycle.model_validate(row) for row in rows.mappings()]
