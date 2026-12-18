"""Подготовить один пустой, явно выбранный демонстрационный стенд."""

import argparse
import asyncio
import os
from contextlib import AsyncExitStack
from datetime import UTC, timedelta
from pathlib import Path

from sqlalchemy import func, inspect, or_, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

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
from app.db.base import Base
from app.db.session import engine, session_factory
from app.demo_data import Example, read_example
from app.files import storage
from app.projects import service as projects
from app.projects.repository import ProjectRepository
from app.projects.schemas import Assignment, AttachDocument, EditDraft, ProjectCard
from app.reviews import service as reviews
from app.reviews.models import CycleState
from app.reviews.repository import ReviewRepository
from app.revisions import service as revisions
from app.revisions.repository import RevisionRepository
from app.users import service as users
from app.users.repository import UserRepository
from app.users.schemas import Credentials, NewEmployee


class DemoError(Exception):
    pass


def check_target(mode: str) -> str:
    url = settings.database_url
    database = f"vkr_demo_{mode}"
    if mode not in {"snapshot", "full"} or settings.demo_mode != mode:
        raise DemoError(
            "Укажите соответствующий DEMO_MODE только для отдельного стенда."
        )
    if (
        url.scheme != "postgresql+asyncpg"
        or len(url.hosts()) != 1
        or url.query
        or url.fragment
    ):
        raise DemoError("Неподходящий адрес базы.")
    host = url.hosts()[0]
    container = host["host"] == "db" and host["port"] == 5432
    local = host["host"] in ("localhost", "127.0.0.1") and host["port"] not in (
        None,
        5432,
        5433,
        5434,
    )
    if (
        not (container or local)
        or url.path != "/" + database
        or host["username"] != "vkr_demo"
    ):
        raise DemoError("Разрешена только выделенная база выбранного режима.")
    root = settings.storage_root
    expected = (
        Path("/app/.storage")
        if container
        else PROJECT_ROOT / ".stands" / mode / "documents"
    )
    if root.resolve() != expected or settings.demo_credentials.resolve().is_relative_to(
        root.resolve()
    ):
        raise DemoError("Выберите отдельный каталог документов для этого режима.")
    return database


async def check_empty(session: AsyncSession, database: str) -> None:
    target = (
        await session.execute(select(func.current_database(), func.current_user()))
    ).one()
    if tuple(target) != (database, "vkr_demo"):
        raise DemoError("Сервер не подтвердил имя и пользователя базы.")
    conn = await session.connection()
    tables = await conn.run_sync(lambda c: set(inspect(c).get_table_names()))
    if tables != set(Base.metadata.tables) | {"alembic_version"}:
        raise DemoError("Ожидается пустая база с миграциями приложения.")
    if await session.scalar(
        select(or_(*(select(t).exists() for t in Base.metadata.tables.values())))
    ):
        raise DemoError("База стенда уже содержит данные. Заполнение отменено.")


async def create_people(
    repo: UserRepository, example: Example
) -> dict[str, users.Actor]:
    async def sign_in(alias):
        person = example.accounts[alias]
        creds = Credentials(login=person.login, password=person.password)
        result = await users.login(repo, creds, timedelta(hours=settings.session_hours))
        if not result:
            raise DemoError("Не удалось войти под демонстрационной учётной записью.")
        return await users.authenticate(repo, result[0])

    await users.create_head(repo, example.accounts["head"])
    actors = {"head": await sign_in("head")}
    for alias, account in example.accounts.items():
        if isinstance(account, NewEmployee):
            await users.create_employee(repo, actors["head"], account)
            if alias == "owner" or alias in example.cycles[0].tasks:
                actors[alias] = await sign_in(alias)
    return actors


async def play(
    session: AsyncSession,
    example: Example,
    uploads: dict[str, storage.StagedFile],
    mode: str,
) -> ProjectCard:
    staff = UserRepository(session)
    cards = ProjectRepository(session)
    bundles = RevisionRepository(session)
    attempts = ReviewRepository(session)
    actors = await create_people(staff, example)
    owner = actors["owner"]
    pid = await projects.create_project(
        staff, cards, bundles, attempts, owner, example.project
    )
    files, cycles, tasks = {}, {}, {}

    async def current():
        return await projects.get_card(cards, owner.user, pid)

    def guard(card):
        return dict(draft_cycle_id=card.cycle_id, draft_version=card.draft_version)

    for event in example.events:
        if mode == "snapshot" and event.at > example.stop_after:
            break
        i = event.cycle
        cycle = example.cycles[i]

        def clock(at=event.at):
            return at.astimezone(UTC)

        if event.operation == "prepare":
            if i:
                await reviews.repeat(
                    staff, cards, attempts, bundles, owner, cycles[i - 1]
                )
            previous = example.cycles[i - 1].files if i else []
            for alias in cycle.files:
                if alias in previous:
                    continue
                kind = example.documents[alias][1]
                old = next(
                    (files[k] for k in previous if example.documents[k][1] == kind),
                    None,
                )
                command = AttachDocument(**guard(await current()), document_kind=kind)
                files[alias] = await revisions.attach_document(
                    staff, cards, bundles, owner, pid, command, uploads[alias], old
                )
            for alias, task in cycle.tasks.items():
                card = await current()
                developer = actors[alias].user.id
                existing = next(
                    (t.id for t in card.tasks if t.developer_id == developer), None
                )
                assignment = Assignment(
                    **guard(card),
                    developer_id=developer,
                    instruction=task.instruction,
                    due_at=task.due_at,
                    selection="selected" if task.files else "all",
                    file_ids=[files[k] for k in task.files],
                )
                tasks[i, alias] = await reviews.assign(
                    staff, cards, attempts, owner, pid, assignment, existing
                )
        elif event.operation == "start":
            cycles[i] = await reviews.start_review(
                staff,
                cards,
                attempts,
                bundles,
                owner,
                pid,
                EditDraft(**guard(await current())),
                clock=clock,
            )
        elif event.operation == "withdraw":
            await reviews.withdraw(
                staff, cards, attempts, owner, cycles[i], event.command, clock=clock
            )
        elif event.operation == "note":
            await revisions.add_note(
                staff,
                cards,
                bundles,
                owner,
                (await current()).revision_id,
                event.command,
                clock=clock,
            )
        elif event.operation == "answer":
            await reviews.answer(
                staff,
                cards,
                attempts,
                actors[event.by],
                tasks[i, event.by],
                event.command,
                clock=clock,
            )
        elif event.operation == "approve":
            await reviews.decide(
                staff,
                cards,
                attempts,
                bundles,
                actors["head"],
                cycles[i],
                event.command,
                clock=clock,
            )
    for actor in actors.values():
        await users.logout(staff, actor)
    card = await current()
    expected = (
        (CycleState.TECHNICAL, 1) if mode == "snapshot" else (CycleState.APPROVED, 2)
    )
    if (card.state, card.received) != expected or (
        card.revision_number,
        card.cycle_number,
    ) != (2, 3):
        raise DemoError(
            "Проверьте этап, число ответов и номера редакции и цикла в загруженном проекте."
        )
    return card


def write_accounts(path: Path, example: Example) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        for person in example.accounts.values():
            print(
                person.login, person.password.get_secret_value(), sep="\t", file=stream
            )


async def initialize(mode: str) -> ProjectCard:
    database = check_target(mode)
    try:
        example = read_example(settings.demo_model)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, InvalidDocument):
        raise DemoError(
            "Проверьте порядок событий в demo/model.toml и пути к трём PDF."
        ) from None
    async with session_factory.begin() as s:
        await check_empty(s, database)
    if settings.storage_root.exists() and any(settings.storage_root.iterdir()):
        raise DemoError("Том документов уже содержит данные. Заполнение отменено.")
    if settings.demo_credentials.exists():
        raise DemoError("Файл учётных данных уже существует. Перезапись запрещена.")
    async with AsyncExitStack() as stack:
        uploads = {}
        for key, (path, _) in example.documents.items():
            with path.open("rb") as source:
                uploads[key] = await stack.enter_async_context(
                    storage.stage(source, path.name)
                )
        if len({item.digest for item in uploads.values()}) != len(uploads):
            raise DemoError("Входные PDF должны различаться.")
        # Одна команда заполнения. Сбой до commit отменяет и строки, и публикацию.
        try:
            async with session_factory.begin() as session:
                await check_empty(session, database)
                card = await play(session, example, uploads, mode)
                await session.flush()
                write_accounts(settings.demo_credentials, example)
                for item in uploads.values():
                    item.keep = True
        except IntegrityError:
            for item in uploads.values():
                item.keep = False
            raise
    return card


async def main(mode: str) -> None:
    try:
        card = await initialize(mode)
    except DemoError as exc:
        raise SystemExit(str(exc)) from None
    except (InvalidDocument, TooLarge, StorageUnavailable, OSError):
        raise SystemExit(
            "Проверьте структуру PDF, наличие файлов и права на каталоги стенда."
        ) from None
    except SQLAlchemyError:
        raise SystemExit(
            "Не удалось подтвердить заполнение. Сверьте БД и том перед повтором."
        ) from None
    except (
        AccessDenied,
        AuthenticationRequired,
        ConflictError,
        InvalidAction,
        NotFound,
        ValueError,
    ):
        raise SystemExit(
            "Не удалось создать проект. Проверьте участников, инструкции и порядок событий."
        ) from None
    finally:
        await engine.dispose()
    print(f"Готово · проект № {card.id} · {card.status} · {card.progress}")
    print(f"Файл учётных данных — {settings.demo_credentials}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", required=True, choices=["snapshot", "full"])
    asyncio.run(main(parser.parse_args().mode))
