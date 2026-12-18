"""Создание первого руководителя через python -m app.users.cli."""

import asyncio
import warnings
from getpass import GetPassWarning, getpass

from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError

from app.db.session import engine, session_factory, unique_constraint
from app.users.repository import UserRepository
from app.users.schemas import NewAccount
from app.users.service import create_head


async def initialize(command: NewAccount) -> bool:
    try:
        async with session_factory.begin() as session:
            await create_head(UserRepository(session), command)
    except IntegrityError as exc:
        if unique_constraint(exc) in {"uq_users_one_head", "uq_users_login"}:
            return False
        raise
    finally:
        await engine.dispose()
    return True


def main() -> None:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", GetPassWarning)
            command = NewAccount(
                name=input("Имя: "),
                login=input("Логин: "),
                password=getpass("Пароль: "),
            )
    except (GetPassWarning, EOFError):
        raise SystemExit(
            "Запустите команду в терминале со скрытым вводом пароля."
        ) from None
    except ValidationError:
        raise SystemExit("Проверьте имя, логин и пароль.") from None
    if not asyncio.run(initialize(command)):
        raise SystemExit("Руководитель уже создан или логин занят.")
    print("Руководитель создан.")


if __name__ == "__main__":
    main()
