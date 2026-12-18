from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import IntegrityError

from app.api.router import api_router
from app.core.config import PROJECT_ROOT, settings
from app.core.errors import (
    AccessDenied,
    AuthenticationRequired,
    ConflictError,
    InvalidAction,
    InvalidDocument,
    NotFound,
    StorageUnavailable,
    TooLarge,
)
from app.core.web import SESSION_COOKIE, problem, redirect
from app.db.session import engine, unique_constraint
from app.projects.router import handle_project_conflict
from app.projects.router import router as project_router
from app.projects.service import ProjectConflict
from app.reports.router import router as report_router
from app.reviews.router import router as review_router
from app.revisions.router import router as revision_router
from app.users.router import web


# выполнение кода при запуске и завершении приложения
@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    try:
        yield
    finally:
        # закрываем все соединения из пула и заменяем сам пул на новый и пустой
        await engine.dispose()


app = FastAPI(
    title=settings.app_name,
    version="0.1.0",
    # Даже при локальной отладке не отправляем клиенту стек и сведения о БД.
    debug=False,
    lifespan=lifespan,
)  # создаем ASGI-приложение

# подключаем центральный маршрутизатор со всеми эндпоинтами
app.include_router(api_router)
app.include_router(web)
app.include_router(project_router)
app.include_router(revision_router)
app.include_router(review_router)
app.include_router(report_router)
app.add_exception_handler(ProjectConflict, handle_project_conflict)
app.mount("/static", StaticFiles(directory=PROJECT_ROOT / "app/static"), name="static")


@app.exception_handler(AuthenticationRequired)
async def unauthenticated(request: Request, exc: AuthenticationRequired) -> Response:
    if request.url.path.startswith("/api/"):
        response = problem(request, 401, "Требуется вход.")
    else:
        response = redirect(request, "login_page")
    response.delete_cookie(SESSION_COOKIE)
    return response


@app.exception_handler(AccessDenied)
async def forbidden(request: Request, exc: AccessDenied) -> Response:
    return problem(
        request, 403, "Действие недоступно. Проверьте права или обновите страницу."
    )


@app.exception_handler(NotFound)
async def not_found(request: Request, exc: NotFound) -> Response:
    return problem(request, 404, "Запись не найдена.")


@app.exception_handler(ConflictError)
async def handle_conflict(request: Request, exc: ConflictError) -> Response:
    return problem(request, 409, str(exc))


@app.exception_handler(IntegrityError)
async def handle_integrity_error(request: Request, exc: IntegrityError) -> Response:
    # Только обработчик конкретной команды задаёт допустимые имена и сообщения.
    conflicts = getattr(request.state, "unique_conflicts", {})
    name = unique_constraint(exc)
    if name and name in conflicts:
        return problem(request, 409, conflicts[name])
    raise exc


@app.exception_handler(InvalidAction)
@app.exception_handler(InvalidDocument)
async def invalid_input(
    request: Request, exc: InvalidDocument | InvalidAction
) -> Response:
    return problem(request, 422, str(exc))


@app.exception_handler(TooLarge)
async def too_large(request: Request, exc: TooLarge) -> Response:
    return problem(request, 413, "Превышен допустимый размер файла или формы.")


@app.exception_handler(StorageUnavailable)
async def storage_unavailable(request: Request, exc: StorageUnavailable) -> Response:
    return problem(
        request,
        503,
        "Документ недоступен. Обновите карточку или обратитесь к администратору.",
    )
