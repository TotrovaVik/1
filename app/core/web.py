import hmac
from secrets import compare_digest

from fastapi import Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ValidationError
from starlette.datastructures import FormData

from app.core.config import PROJECT_ROOT
from app.core.errors import AccessDenied, InvalidAction
from app.core.time import duration, local

templates = Jinja2Templates(directory=PROJECT_ROOT / "app/templates")
templates.env.filters["duration"] = duration
templates.env.filters["local_time"] = lambda value: local(value).strftime(
    "%d.%m.%Y %H:%M:%S"
)
templates.env.filters["form_time"] = lambda value: (
    local(value).replace(tzinfo=None).isoformat()
)
SESSION_COOKIE = "session"
LOGIN_COOKIE = "login_nonce"


def page(
    request: Request, template: str, status: int = 200, **data: object
) -> Response:
    return templates.TemplateResponse(
        request,
        template,
        data,
        status_code=status,
        headers={
            "Cache-Control": "no-store",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "same-origin",
        },
    )


def problem(request: Request, status: int, message: str) -> Response:
    if request.url.path.startswith("/api/") or "text/html" not in request.headers.get(
        "accept", ""
    ):
        return JSONResponse({"detail": message}, status_code=status)
    return page(request, "error.html", status, message=message, status_code=status)


def redirect(request: Request, route: str) -> RedirectResponse:
    return RedirectResponse(request.url_for(route), status_code=303)


def set_cookie(
    request: Request,
    response: Response,
    key: str,
    value: str,
    max_age: int | None = None,
) -> None:
    response.set_cookie(
        key,
        value,
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="lax",
        max_age=max_age,
    )


def csrf_token(secret: str) -> str:
    # Клиент видит в форме только подпись. До входа ключом служит отдельная cookie.
    return hmac.digest(secret.encode(), b"csrf", "sha256").hex()


def form_key(request: Request, *, login: bool = False) -> str:
    key = request.cookies.get(LOGIN_COOKIE if login else SESSION_COOKIE)
    origin = request.headers.get("origin")
    if not key or (origin and origin != str(request.base_url).rstrip("/")):
        raise AccessDenied
    return key


def verified_fields(form: FormData, key: str, multiple: str | None = None) -> dict:
    data = dict(form)
    extra = 0
    if multiple is not None and multiple in form:
        data[multiple] = form.getlist(multiple)
        extra = len(data[multiple]) - 1
    token = data.pop("csrf", None)
    if (
        len(form.multi_items()) != len(form) + extra
        or not isinstance(token, str)
        or not compare_digest(token.encode(), csrf_token(key).encode())
    ):
        raise AccessDenied
    return data


async def read_form(
    request: Request, *, login: bool = False, multiple: str | None = None
) -> dict:
    key = form_key(request, login=login)
    async with request.form(max_files=0) as form:
        return verified_fields(form, key, multiple)


async def read_command[T: BaseModel](
    request: Request, schema: type[T], message: str
) -> T:
    try:
        return schema.model_validate(await read_form(request))
    except ValidationError:
        raise InvalidAction(message) from None
