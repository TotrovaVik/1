from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.users.models import Role, User, UserSession
from app.users.schemas import UserRead


class UserRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_users(self) -> list[User]:
        result = await self._session.scalars(select(User).order_by(User.id))
        return list(result)

    async def active_developers(self) -> list[UserRead]:
        rows = await self._session.execute(
            select(User.id, User.name)
            .where(User.role == Role.DEVELOPER, User.is_active)
            .order_by(User.id)
        )
        return [UserRead.model_validate(row) for row in rows]

    async def add(self, user: User) -> None:
        self._session.add(user)
        await self._session.flush()

    async def by_login(self, login: str) -> User | None:
        return await self._session.scalar(select(User).where(User.login == login))

    async def get_for_update(self, user_id: int) -> User | None:
        # Пока ждали блокировку, уже загруженный объект мог устареть.
        return await self._session.get(
            User, user_id, with_for_update=True, populate_existing=True
        )

    async def get_for_share(self, user_id: int) -> User | None:
        return await self._session.get(
            User, user_id, with_for_update={"read": True}, populate_existing=True
        )

    async def lock_users(self, ids: set[int]) -> dict[int, User]:
        rows = await self._session.scalars(
            select(User)
            .where(User.id.in_(ids))
            .order_by(User.id)
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
        return {user.id: user for user in rows}

    async def session_owner(self, digest: bytes) -> tuple[User, UserSession] | None:
        result = await self._session.execute(
            select(User, UserSession)
            .join(UserSession)
            .where(UserSession.token_hash == digest)
        )
        row = result.one_or_none()
        return (row[0], row[1]) if row else None

    async def lock_session(self, digest: bytes) -> UserSession | None:
        return await self._session.get(
            UserSession, digest, with_for_update={"read": True}, populate_existing=True
        )

    async def add_session(self, record: UserSession) -> None:
        self._session.add(record)
        await self._session.flush()

    async def remove_session(self, digest: bytes) -> None:
        await self._session.execute(
            delete(UserSession).where(UserSession.token_hash == digest)
        )

    async def disable(self, user: User) -> None:
        user.is_active = False
        await self._session.flush()
        await self._session.execute(
            delete(UserSession).where(UserSession.user_id == user.id)
        )
