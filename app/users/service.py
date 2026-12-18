import asyncio
import hashlib
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError

from app.core.errors import AccessDenied, AuthenticationRequired, NotFound
from app.users.models import Role, User, UserSession
from app.users.repository import UserRepository
from app.users.schemas import Credentials, Employee, NewAccount, NewEmployee, UserRead

_hasher = PasswordHasher(type=Type.ID)


@dataclass(frozen=True)
class Actor:
    user: Employee
    digest: bytes = field(repr=False)


def session_now() -> datetime:
    return datetime.now(UTC)


def token_digest(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


def require_role(user: Employee, role: Role) -> None:
    if not user.is_active or user.role != role:
        raise AccessDenied


def _check_session(user: User | None, record: UserSession | None) -> Employee:
    if (
        user is None
        or not user.is_active
        or record is None
        or record.user_id != user.id
        or session_now() >= record.expires_at
    ):
        raise AuthenticationRequired
    return Employee.model_validate(user)


async def authenticate(users: UserRepository, token: str | None) -> Actor:
    if not token:
        raise AuthenticationRequired
    digest = token_digest(token)
    pair = await users.session_owner(digest)
    if pair is None:
        raise AuthenticationRequired
    return Actor(_check_session(*pair), digest)


async def login(
    users: UserRepository, command: Credentials, lifetime: timedelta
) -> tuple[str, Role] | None:
    user = await users.by_login(command.login)
    if not user or not user.is_active or not user.password_hash:
        return None
    password_hash = user.password_hash
    try:
        await asyncio.to_thread(
            _hasher.verify, password_hash, command.password.get_secret_value()
        )
    except (InvalidHashError, VerificationError):
        return None
    # Проверка пароля выполняется без блокировки. За это время доступ мог измениться.
    current = await users.get_for_share(user.id)
    if (
        not current
        or not current.is_active
        or current.password_hash != password_hash
        or current.login != command.login
    ):
        return None
    token = secrets.token_urlsafe(32)
    await users.add_session(
        UserSession(
            token_hash=token_digest(token),
            user_id=current.id,
            expires_at=session_now() + lifetime,
        )
    )
    return token, Role(current.role)


async def logout(users: UserRepository, actor: Actor) -> None:
    await users.remove_session(actor.digest)


async def list_users(users: UserRepository, viewer: Employee) -> list[Employee]:
    require_role(viewer, Role.HEAD)
    return [Employee.model_validate(user) for user in await users.list_users()]


async def list_developers(users: UserRepository, viewer: Employee) -> list[UserRead]:
    require_role(viewer, Role.MANAGER)
    return await users.active_developers()


async def _account(command: NewAccount, role: Role) -> User:
    encoded = await asyncio.to_thread(_hasher.hash, command.password.get_secret_value())
    return User(
        name=command.name,
        login=command.login,
        password_hash=encoded,
        role=role.value,
        is_active=True,
    )


async def create_head(users: UserRepository, command: NewAccount) -> None:
    await users.add(await _account(command, Role.HEAD))


async def lock_actor(users: UserRepository, actor: Actor) -> Employee:
    user = await users.get_for_share(actor.user.id)
    return _check_session(user, await users.lock_session(actor.digest))


async def lock_participants(
    users: UserRepository, actor: Actor, ids: set[int]
) -> dict[int, Employee]:
    people = await users.lock_users(ids | {actor.user.id})
    _check_session(people.get(actor.user.id), await users.lock_session(actor.digest))
    return {uid: Employee.model_validate(user) for uid, user in people.items()}


async def create_employee(
    users: UserRepository, actor: Actor, command: NewEmployee
) -> None:
    require_role(actor.user, Role.HEAD)
    employee = await _account(command, command.role)
    current = await lock_actor(users, actor)
    require_role(current, Role.HEAD)
    await users.add(employee)


async def disable_employee(users: UserRepository, actor: Actor, user_id: int) -> None:
    require_role(actor.user, Role.HEAD)
    if user_id == actor.user.id:
        raise AccessDenied
    # Сразу берём нужный режим блокировки, всегда в порядке ID.
    if actor.user.id < user_id:
        head = await users.get_for_share(actor.user.id)
        target = await users.get_for_update(user_id)
    else:
        target = await users.get_for_update(user_id)
        head = await users.get_for_share(actor.user.id)
    current = _check_session(head, await users.lock_session(actor.digest))
    require_role(current, Role.HEAD)
    if target is None:
        raise NotFound
    if target.role == Role.HEAD:
        raise AccessDenied
    if target.is_active:
        await users.disable(target)
