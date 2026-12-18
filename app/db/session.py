from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import settings

# центральный объект SQLAlchemy для взаимодействия с асинхронным драйвером БД
engine = create_async_engine(
    str(settings.database_url),  # url database
    pool_pre_ping=True,  # проверка соединения с БД перед выдачей его из пула
    hide_parameters=True,
)

# фабрика создания новых сессий
session_factory = async_sessionmaker(
    bind=engine,
    expire_on_commit=False,
)


# зависимость для получения сессии(FastAPI)
async def get_session() -> AsyncIterator[AsyncSession]:
    async with session_factory() as session:
        yield session


# alias для упрощения аннотации типа
type SessionDep = Annotated[AsyncSession, Depends(get_session)]


async def get_transaction(session: SessionDep) -> AsyncIterator[AsyncSession]:
    async with session.begin():
        yield session


# Завершаем транзакцию до отправки HTTP-ответа, включая проверку ограничений БД.
type TxDep = Annotated[AsyncSession, Depends(get_transaction, scope="function")]


def unique_constraint(exc: IntegrityError) -> str | None:
    if getattr(exc.orig, "sqlstate", None) != "23505":
        return None
    return getattr(getattr(exc.orig, "__cause__", None), "constraint_name", None)


async def get_snapshot(session: SessionDep) -> AsyncIterator[AsyncSession]:
    """Один снимок до аутентификации для составных страниц."""
    async with session.begin():
        # Сессия на внешней транзакции (SAVEPOINT) наследует её уровень.
        if isinstance(session.bind, AsyncEngine):
            await session.connection(
                execution_options={"isolation_level": "REPEATABLE READ"}
            )
        yield session


type SnapshotDep = Annotated[AsyncSession, Depends(get_snapshot, scope="function")]
