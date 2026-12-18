import re
from datetime import UTC, datetime, timedelta

import pytest
from argon2 import PasswordHasher
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.users import service
from app.users.models import User, UserSession
from app.users.repository import UserRepository

type Sessions = async_sessionmaker[AsyncSession]
PASSWORD = "  пример пароля  "


@pytest.fixture(scope="module")
def encoded() -> str:
    return PasswordHasher().hash(PASSWORD)


@pytest.fixture
async def accounts(test_session_factory: Sessions, encoded: str):
    # Отрицательные ID не пересекаются со счётчиком новых записей.
    async with test_session_factory.begin() as s:
        for uid, name, login, role in (
            (-58, "Анна", "dev1", "developer"),
            (-89, "Борис", "dev2", "developer"),
            (-50, "Анна", "dev3", "developer"),
            (-77, "Глава", "chief", "head"),
            (-69, "Менеджер", "manager", "manager"),
        ):
            s.add(
                User(
                    id=uid,
                    name=name,
                    login=login,
                    password_hash=encoded,
                    role=role,
                    is_active=True,
                )
            )
        s.add(
            User(
                id=-49,
                name="Скрытый",
                login="disabled",
                password_hash=encoded,
                role="developer",
                is_active=False,
            )
        )
        s.add(
            User(
                id=-48,
                name="Старый",
                login="legacy.-48",
                role="developer",
                is_active=False,
            )
        )


async def csrf(client: AsyncClient, path: str) -> str:
    response = await client.get(path)
    assert response.status_code == 200
    return re.search(r'name="csrf" value="([^"]+)"', response.text)[1]


async def sign_in(client: AsyncClient, login="chief", password=PASSWORD):
    token = await csrf(client, "/login")
    return await client.post(
        "/login", data=dict(csrf=token, login=login, password=password)
    )


async def session_count(factory: Sessions) -> int:
    async with factory() as s:
        return await s.scalar(select(func.count()).select_from(UserSession))


@pytest.fixture
async def head(client: AsyncClient, accounts) -> str:
    response = await sign_in(client, "  CHIEF ")
    assert response.status_code == 303 and response.headers["location"].endswith(
        "/users"
    )
    return await csrf(client, "/users")


async def test_empty_list_and_anonymous_access(
    client: AsyncClient, test_session_factory: Sessions
):
    async with test_session_factory() as s:
        assert await UserRepository(s).list_users() == []
    assert (await client.get("/api/v1/users")).status_code == 401
    for url in ("/", "/users"):
        r = await client.get(url)
        assert r.status_code == 303 and r.headers["location"].endswith("/login")
    client.cookies.set("session", "wrong", domain="testserver.local")
    assert (await client.get("/api/v1/users")).status_code == 401
    assert "session" not in client.cookies


async def test_get_users_returns_users(client: AsyncClient, head: str, encoded: str):
    response = await client.get("/api/v1/users")
    assert response.status_code == 200
    data = response.json()
    assert [row["id"] for row in data] == [-89, -77, -69, -58, -50, -49, -48]
    assert [row["name"] for row in data] == [
        "Борис",
        "Глава",
        "Менеджер",
        "Анна",
        "Анна",
        "Скрытый",
        "Старый",
    ]
    assert all(set(row) == {"id", "name"} for row in data)
    html = await client.get("/users")
    assert html.status_code == 200 and "Отключён" in html.text
    for secret in (encoded, PASSWORD, client.cookies["session"]):
        assert secret not in html.text and secret not in response.text


@pytest.mark.parametrize("role", ["manager", "dev1"])
async def test_restricted_lists_and_mutations(client: AsyncClient, accounts, role: str):
    assert (await sign_in(client, role)).status_code == 303
    page = await client.get("/")
    assert page.status_code == 200
    if role == "manager":
        assert (
            "ID -58" in page.text
            and "ID -50" in page.text
            and page.text.count("Анна") == 2
        )
        assert (
            "dev1" not in page.text
            and "Скрытый" not in page.text
            and "Старый" not in page.text
        )
    else:
        assert "Борис" not in page.text and "ID -50" not in page.text
    for path in ("/users", "/api/v1/users"):
        assert (await client.get(path)).status_code == 403
    form = dict(csrf=await csrf(client, "/"))
    for path in ("/users/-89/disable", "/users"):
        assert (await client.post(path, data=form)).status_code == 403


async def test_create_and_normalize_employee(
    client: AsyncClient, head: str, test_session_factory: Sessions
):
    name = "<script>тест</script>".ljust(100, "а")
    fields = dict(
        csrf=head,
        name=" " + name + " ",
        login="  ТЕСТ.Имя ",
        role="developer",
        password=PASSWORD,
    )
    r = await client.post("/users", data=fields)
    assert r.status_code == 303
    async with test_session_factory() as s:
        user = await UserRepository(s).by_login("тест.имя")
        assert user.name == name and user.is_active
        assert user.password_hash.startswith("$argon2id$")
        assert PasswordHasher().verify(user.password_hash, PASSWORD)
    page = await client.get("/users")
    assert "<script>тест" not in page.text and "&lt;script&gt;тест" in page.text
    duplicate = await client.post(
        "/users", data=fields | {"login": "тест.имя"}, headers={"accept": "text/html"}
    )
    assert duplicate.status_code == 409 and "логин уже занят" in duplicate.text
    assert PASSWORD not in duplicate.text
    assert (await sign_in(client, "Тест.ИМЯ", PASSWORD.strip())).status_code == 401
    assert (await sign_in(client, " Тест.ИМЯ ")).status_code == 303


async def test_invalid_accounts(
    client: AsyncClient, head: str, test_session_factory: Sessions
):
    fields = dict(csrf=head, name="Имя", login="new", role="manager", password=PASSWORD)
    for change in (
        dict(name=" "),
        dict(name="Ю" * 101),
        dict(login=" "),
        dict(password=""),
        dict(password=" \t"),
        dict(role="head"),
        dict(role="guest"),
        dict(is_active="true"),
        dict(id="-69"),
    ):
        r = await client.post("/users", data=fields | change)
        assert r.status_code == 422
        assert PASSWORD not in r.text and "password" not in r.text
    async with test_session_factory() as s:
        assert len(await UserRepository(s).list_users()) == 7


async def test_same_login_failure(
    client: AsyncClient, accounts, test_session_factory: Sessions
):
    responses = []
    for login, password in (
        ("chief", "неверный"),
        ("nobody", PASSWORD),
        ("disabled", PASSWORD),
        ("legacy.-48", PASSWORD),
    ):
        r = await sign_in(client, login, password)
        assert r.status_code == 401 and "Неверный логин или пароль" in r.text
        assert password not in r.text
        responses.append(r.text)
    assert len(set(responses)) == 1
    assert await session_count(test_session_factory) == 0


async def test_expiry_and_cookie_flags(
    client: AsyncClient, accounts, test_session_factory: Sessions, monkeypatch
):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(service, "session_now", lambda: now)
    client.base_url = "https://testserver"
    r = await sign_in(client)
    cookie = next(
        v for v in r.headers.get_list("set-cookie") if v.startswith("session=")
    )
    for flag in ("HttpOnly", "SameSite=lax", "Secure", "Max-Age=28800"):
        assert flag in cookie
    raw = client.cookies["session"]
    async with test_session_factory() as s:
        row = (await s.scalars(select(UserSession))).one()
        assert row.token_hash == service.token_digest(raw) and len(row.token_hash) == 32
        assert row.expires_at == now + timedelta(hours=8)
    now = row.expires_at - timedelta(microseconds=1)
    assert (await client.get("/api/v1/users")).status_code == 200
    now = row.expires_at
    assert (await client.get("/api/v1/users")).status_code == 401
    assert "session" not in client.cookies
    client.cookies.set("session", raw, domain="testserver.local")
    assert (await client.post("/logout")).status_code == 303
    assert "session" not in client.cookies
    assert await session_count(test_session_factory) == 1


async def test_sessions_and_disable(
    client: AsyncClient, head: str, test_session_factory: Sessions
):
    from app.main import app

    async with (
        AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as first,
        AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as second,
    ):
        for browser in (first, second):
            assert (await sign_in(browser, "dev1")).status_code == 303
        assert first.cookies["session"] != second.cookies["session"]
        assert await session_count(test_session_factory) == 3
        assert (
            await first.post("/logout", data={"csrf": await csrf(first, "/")})
        ).status_code == 303
        assert (await first.get("/")).status_code == 303
        assert (await second.get("/")).status_code == 200
        assert await session_count(test_session_factory) == 2
        assert (await sign_in(first, "dev1")).status_code == 303
        for _ in range(2):
            assert (
                await client.post("/users/-58/disable", data=dict(csrf=head))
            ).status_code == 303
            assert await session_count(test_session_factory) == 1
        for browser in (first, second):
            assert (await browser.get("/")).status_code == 303
        assert (await sign_in(first, "dev1")).status_code == 401
    assert (
        await client.post("/users/-77/disable", data=dict(csrf=head))
    ).status_code == 403
    assert (
        await client.post("/users/99/disable", data=dict(csrf=head))
    ).status_code == 404
    assert (
        await client.post("/users/-89/disable", data=dict(csrf=head, role="head"))
    ).status_code == 422
    async with test_session_factory() as s:
        assert (await s.get(User, -77)).is_active
        assert (await s.get(User, -89)).is_active
        assert not (await s.get(User, -58)).is_active


async def test_csrf_all_forms(
    client: AsyncClient, accounts, test_session_factory: Sessions
):
    login_csrf = await csrf(client, "/login")
    data = dict(login="chief", password=PASSWORD)
    for fake in ("", "fake"):
        assert (
            await client.post("/login", data=data | dict(csrf=fake))
        ).status_code == 403
    assert await session_count(test_session_factory) == 0
    assert (await sign_in(client)).status_code == 303
    valid = await csrf(client, "/users")
    for path in ("/users", "/users/-58/disable", "/logout"):
        for bad in ({}, dict(csrf="wrong"), dict(csrf=login_csrf)):
            assert (await client.post(path, data=bad)).status_code == 403
        assert (
            await client.post(
                path, data=dict(csrf=valid), headers={"origin": "https://other.invalid"}
            )
        ).status_code == 403
    assert (await client.get("/users")).status_code == 200
    async with test_session_factory() as s:
        assert (await s.get(User, -58)).is_active
        assert len(await UserRepository(s).list_users()) == 7
    assert await session_count(test_session_factory) == 1


async def test_expired_after_lock_prevents_creation(
    client: AsyncClient, head: str, test_session_factory: Sessions, monkeypatch
):
    lock = UserRepository.lock_session

    async def lock_at_expiry(self, digest):
        row = await lock(self, digest)
        monkeypatch.setattr(service, "session_now", lambda: row.expires_at)
        return row

    monkeypatch.setattr(UserRepository, "lock_session", lock_at_expiry)
    response = await client.post(
        "/users",
        data=dict(
            csrf=head, name="Анна", login="added", password=PASSWORD, role="manager"
        ),
    )
    assert response.status_code == 303 and response.headers["location"].endswith(
        "/login"
    )
    assert "session" not in client.cookies
    async with test_session_factory() as s:
        assert await UserRepository(s).by_login("added") is None
