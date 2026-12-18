import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from app.core.errors import InvalidAction, NotFound
from app.core.time import deadline, local, now
from app.projects.schemas import ProjectCard
from app.reports.repository import CardMetrics, ReportRepository
from app.users.models import Role
from app.users.schemas import Employee
from app.users.service import require_role


@dataclass(frozen=True)
class Share:
    numerator: int
    denominator: int

    @property
    def value(self) -> Decimal | None:
        if self.denominator == 0:
            return None
        return Decimal(self.numerator) / self.denominator

    @property
    def label(self) -> str:
        value = self.value
        if value is None:
            return "Нет данных"
        number = f"{value * 100:.1f}".removesuffix(".0").replace(".", ",")
        return f"{number} %"


@dataclass(frozen=True)
class MonthlyReport:
    month: str
    returns: Share
    timely: Share


def month_bounds(month: str) -> tuple[datetime, datetime]:
    try:
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}", month):
            raise ValueError
        year, number = map(int, month.split("-"))
        start = datetime(year, number, 1)
        end = (
            datetime(year + 1, 1, 1) if number == 12 else datetime(year, number + 1, 1)
        )
        return deadline(start), deadline(end)
    except (ValueError, OverflowError):
        raise InvalidAction("Укажите существующий месяц в формате ГГГГ-ММ.") from None


def _owner(viewer: Employee) -> int | None:
    if viewer.role == Role.HEAD and viewer.is_active:
        return None
    require_role(viewer, Role.MANAGER)
    return viewer.id


async def card_metrics(
    reports: ReportRepository, viewer: Employee, card: ProjectCard
) -> CardMetrics:
    owner = _owner(viewer)
    if owner is not None and owner != card.owner_id:
        raise NotFound
    return await reports.card(card.id)


async def monthly_report(
    reports: ReportRepository, viewer: Employee, month: str | None
) -> MonthlyReport:
    owner = _owner(viewer)
    if month is None:
        month = local(now()).strftime("%Y-%m")
    counts = await reports.period(owner, *month_bounds(month))
    return MonthlyReport(
        month,
        Share(counts.returned, counts.resolved),
        Share(counts.on_time, counts.with_deadline),
    )
