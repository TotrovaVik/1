from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import case, func, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from app.projects.models import Project
from app.reviews.models import CycleState, ReviewCycle, ReviewTask


@dataclass(frozen=True)
class CardMetrics:
    attempts: int
    total_time: timedelta | None
    review_time: timedelta | None

    @property
    def between_cycles(self) -> timedelta | None:
        if self.total_time is None or self.review_time is None:
            return None
        return self.total_time - self.review_time


@dataclass(frozen=True)
class Counts:
    returned: int
    resolved: int
    on_time: int
    with_deadline: int


class ReportRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def card(self, project_id: int) -> CardMetrics:
        # Одна строка на запущенный цикл, включая отозванные.
        c = ReviewCycle
        approved = c.state == CycleState.APPROVED
        total = func.max(c.finished_at).filter(approved) - func.min(c.started_at)
        review = func.sum(c.finished_at - c.started_at)
        query = select(
            func.count(),
            case((func.bool_or(approved), total)),
            case((func.bool_or(approved), review)),
        ).where(c.project_id == project_id, c.started_at.is_not(None))
        return CardMetrics(*(await self._session.execute(query)).one())

    async def period(
        self, owner_id: int | None, start: datetime, end: datetime
    ) -> Counts:
        # Сначала ограничиваем область видимости и период завершения.
        c, t = ReviewCycle, ReviewTask
        cycles = (
            select(c.id, c.state)
            .join(Project, Project.id == c.project_id)
            .where(
                c.finished_at >= start, c.finished_at < end, c.started_at.is_not(None)
            )
        )
        if owner_id is not None:
            cycles = cycles.where(Project.owner_id == owner_id)
        period = cycles.cte("period")
        # Агрегируем исходы до соединения с поручениями.
        outcomes = (
            select(
                func.count()
                .filter(period.c.state != CycleState.APPROVED)
                .label("returned"),
                func.count().label("resolved"),
            )
            .where(
                period.c.state.in_(
                    [
                        CycleState.RETURNED_BY_DEVELOPER,
                        CycleState.RETURNED_BY_HEAD,
                        CycleState.APPROVED,
                    ]
                )
            )
            .subquery()
        )
        deadlines = (
            select(
                func.count().filter(t.answered_at <= t.due_at).label("on_time"),
                func.count().label("with_deadline"),
            )
            .select_from(period)
            .join(t, t.cycle_id == period.c.id)
            .where(
                t.answered_at.is_not(None),
                t.revoked_at.is_(None),
                t.due_at.is_not(None),
            )
            .subquery()
        )
        query = select(outcomes, deadlines).select_from(
            outcomes.join(deadlines, true())
        )
        return Counts(*(await self._session.execute(query)).one())
