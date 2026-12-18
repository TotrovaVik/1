import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.users.models import User, UserSession
from app.users.service import token_digest


def checked_database_url(database_url: str | None) -> str:
    if not database_url:
        pytest.fail(
            "DATABASE_URL is not set for tests",
            pytrace=False,
        )

    try:
        url = make_url(database_url)
    except (ArgumentError, ValueError):
        pytest.fail("Invalid test DATABASE_URL", pytrace=False)

    # Параметры строки запроса могут заменить уже проверенный адрес у драйвера.
    if (
        url.drivername != "postgresql+asyncpg"
        or url.database != "app_test_db"
        or url.username != "test"
        or url.host not in {"127.0.0.1", "localhost"}
        or url.port == 5433
        or url.query
    ):
        pytest.fail(
            "Tests must use the local app_test_db database",
            pytrace=False,
        )

    return database_url


@pytest.fixture(scope="session")
def test_database_url() -> str:
    return checked_database_url(os.environ.get("DATABASE_URL"))


@pytest_asyncio.fixture
async def test_engine(test_database_url: str) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(test_database_url)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
def independent_sessions(test_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Реальные транзакции. Тест сам очищает свои зафиксированные данные."""
    return async_sessionmaker(test_engine, expire_on_commit=False)


@pytest_asyncio.fixture
async def test_session_factory(
    test_engine: AsyncEngine,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with test_engine.connect() as connection:
        transaction = await connection.begin()
        try:
            yield async_sessionmaker(
                bind=connection,
                expire_on_commit=False,
                join_transaction_mode="create_savepoint",
            )
        finally:
            await transaction.rollback()


@pytest_asyncio.fixture
async def client(
    store,
    test_session_factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[AsyncClient]:
    from app.db.session import get_session
    from app.main import app

    async def override_get_session() -> AsyncIterator[AsyncSession]:
        async with test_session_factory() as session:
            yield session

    app.dependency_overrides[get_session] = override_get_session

    try:
        transport = ASGITransport(app=app)

        async with AsyncClient(
            transport=transport,
            base_url="http://testserver",
        ) as async_client:
            yield async_client
    finally:
        app.dependency_overrides.pop(get_session, None)


@pytest.fixture
async def team(
    client: AsyncClient, test_session_factory: async_sessionmaker[AsyncSession]
) -> dict[str, str]:
    tokens = {}
    async with test_session_factory.begin() as s:
        for i, login in enumerate(
            ("manager", "other", "head", "developer", "second", "third", "fourth"),
            start=1,
        ):
            role = "developer" if i >= 4 else ("manager" if login == "other" else login)
            s.add(
                User(
                    id=-i,
                    name=login,
                    login=login,
                    password_hash="unused",
                    is_active=True,
                    role=role,
                )
            )
            tokens[login] = uuid4().hex
        await s.flush()
        for i, token in enumerate(tokens.values(), start=1):
            s.add(
                UserSession(
                    token_hash=token_digest(token),
                    user_id=-i,
                    expires_at=datetime.now(UTC) + timedelta(hours=1),
                )
            )
    client.cookies.set("session", tokens["manager"])
    return tokens


@pytest.fixture
def store(tmp_path, monkeypatch, test_database_url):
    from app.core.config import settings

    monkeypatch.setattr(settings, "storage_root", tmp_path)
    return tmp_path


@pytest.fixture
def at(monkeypatch, test_database_url):
    """Фиксируем только часы событий. Сроки сеансов отсчитываются как обычно."""
    from functools import partial

    from app.core.time import deadline
    from app.reviews import service as reviews
    from app.revisions import service as revisions

    def set_time(local_date: str):
        nonlocal stamp
        stamp = deadline(datetime.fromisoformat(local_date))

    stamp = None

    def clock():
        assert stamp is not None
        return stamp

    for action in ("start_review", "answer", "withdraw", "decide", "close_project"):
        monkeypatch.setattr(
            reviews, action, partial(getattr(reviews, action), clock=clock)
        )
    monkeypatch.setattr(revisions, "add_note", partial(revisions.add_note, clock=clock))
    return set_time
