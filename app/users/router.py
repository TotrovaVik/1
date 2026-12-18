import secrets
from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Request, Response
from pydantic import ValidationError

from app.core.config import settings
from app.core.web import (
    LOGIN_COOKIE,
    SESSION_COOKIE,
    csrf_token,
    page,
    problem,
    read_form,
    redirect,
    set_cookie,
    templates,
)
from app.db.session import TxDep
from app.users import service
from app.users.models import Role
from app.users.repository import UserRepository
from app.users.schemas import Credentials, NewEmployee, UserRead

router = APIRouter(prefix="/users", tags=["users"])
web = APIRouter(include_in_schema=False)
templates.env.globals["roles"] = {
    Role.HEAD: "Руководитель",
    Role.MANAGER: "Менеджер",
    Role.DEVELOPER: "Разработчик",
}


async def current_actor(request: Request, session: TxDep) -> service.Actor:
    return await service.authenticate(
        UserRepository(session), request.cookies.get(SESSION_COOKIE)
    )


type ActorDep = Annotated[service.Actor, Depends(current_actor)]


@router.get("", response_model=list[UserRead])
async def get_users(session: TxDep, actor: ActorDep) -> list[UserRead]:
    return await service.list_users(UserRepository(session), actor.user)


def login_form(
    request: Request, error: str | None = None, status: int = 200
) -> Response:
    nonce = request.cookies.get(LOGIN_COOKIE) or secrets.token_urlsafe(32)
    response = page(request, "login.html", status, csrf=csrf_token(nonce), error=error)
    set_cookie(request, response, LOGIN_COOKIE, nonce)
    return response


@web.get("/login")
async def login_page(request: Request) -> Response:
    return login_form(request)


@web.post("/login")
async def sign_in(request: Request, session: TxDep) -> Response:
    fields = await read_form(request, login=True)
    try:
        command = Credentials.model_validate(fields)
    except ValidationError:
        return login_form(request, "Введите логин и пароль.", 422)
    lifetime = timedelta(hours=settings.session_hours)
    result = await service.login(UserRepository(session), command, lifetime)
    if result is None:
        return login_form(request, "Неверный логин или пароль.", 401)
    token, role = result
    response = redirect(
        request,
        {Role.HEAD: "employees", Role.MANAGER: "projects", Role.DEVELOPER: "tasks"}[
            role
        ],
    )
    response.delete_cookie(LOGIN_COOKIE)
    set_cookie(request, response, SESSION_COOKIE, token, int(lifetime.total_seconds()))
    return response


@web.post("/logout")
async def sign_out(request: Request, session: TxDep, actor: ActorDep) -> Response:
    if await read_form(request):
        return problem(request, 422, "Лишние поля формы.")
    await service.logout(UserRepository(session), actor)
    response = redirect(request, "login_page")
    response.delete_cookie(SESSION_COOKIE)
    return response


@web.get("/")
async def home(request: Request, session: TxDep, actor: ActorDep) -> Response:
    if actor.user.role == Role.HEAD:
        return redirect(request, "employees")
    developers = None
    if actor.user.role == Role.MANAGER:
        developers = await service.list_developers(UserRepository(session), actor.user)
    return page(
        request,
        "home.html",
        user=actor.user,
        developers=developers,
        csrf=csrf_token(request.cookies[SESSION_COOKIE]),
    )


@web.get("/users")
async def employees(request: Request, session: TxDep, actor: ActorDep) -> Response:
    staff = await service.list_users(UserRepository(session), actor.user)
    return page(
        request,
        "users.html",
        user=actor.user,
        staff=staff,
        csrf=csrf_token(request.cookies[SESSION_COOKIE]),
    )


@web.post("/users")
async def add_employee(request: Request, session: TxDep, actor: ActorDep) -> Response:
    service.require_role(actor.user, Role.HEAD)
    fields = await read_form(request)
    try:
        command = NewEmployee.model_validate(fields)
    except ValidationError:
        return problem(
            request,
            422,
            "Проверьте имя (до 100 символов), логин, пароль и роль сотрудника.",
        )
    request.state.unique_conflicts = {
        "uq_users_login": "Этот логин уже занят. Выберите другой."
    }
    await service.create_employee(UserRepository(session), actor, command)
    return redirect(request, "employees")


@web.post("/users/{user_id}/disable")
async def disable(
    request: Request,
    session: TxDep,
    actor: ActorDep,
    user_id: Annotated[int, Path(ge=-2147483648, le=2147483647)],
) -> Response:
    if await read_form(request):
        return problem(request, 422, "Лишние поля формы.")
    await service.disable_employee(UserRepository(session), actor, user_id)
    return redirect(request, "employees")
