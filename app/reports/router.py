from fastapi import APIRouter, Request, Response

from app.core.config import settings
from app.core.errors import AccessDenied, InvalidAction
from app.core.web import SESSION_COOKIE, csrf_token, page
from app.db.session import SnapshotDep
from app.reports.repository import ReportRepository
from app.reports.service import monthly_report
from app.users.models import Role
from app.users.router import current_actor

router = APIRouter(include_in_schema=False)


@router.get("/reports")
async def reports(request: Request, session: SnapshotDep) -> Response:
    actor = await current_actor(request, session)
    if actor.user.role == Role.DEVELOPER:
        raise AccessDenied
    params = request.query_params
    if set(params) - {"month"} or len(params.getlist("month")) > 1:
        raise InvalidAction("Выберите один отчётный месяц.")
    report = await monthly_report(
        ReportRepository(session), actor.user, params.get("month")
    )
    return page(
        request,
        "reports.html",
        user=actor.user,
        report=report,
        timezone=settings.timezone.key,
        csrf=csrf_token(request.cookies[SESSION_COOKIE]),
    )
