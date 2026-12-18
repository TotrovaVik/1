"""Сверка остановленного стенда. Ничего не удаляет и не исправляет."""

import asyncio
from pathlib import Path

from sqlalchemy.exc import SQLAlchemyError

from app.core.config import settings
from app.db.session import engine, session_factory
from app.files.storage import matches_record
from app.revisions.models import File
from app.revisions.repository import RevisionRepository


def verify(root: Path, inventory: list[tuple[File, bool]]) -> bool:
    if not root.is_dir() or root.is_symlink():
        print("Каталог документов отсутствует или недоступен.")
        return False
    unknown = {p.name for p in root.iterdir()}
    errors = 0
    unlinked = 0
    for record, linked in inventory:
        key = str(record.storage_key)
        path = root / key
        unknown.discard(key)
        if not linked:
            print(f"Без связи с комплектом · Ф-{record.id} · {key}")
            unlinked += 1
        try:
            if path.is_symlink() or not path.is_file():
                raise FileNotFoundError
            with path.open("rb") as stream:
                valid = matches_record(stream, record.byte_size, record.sha256)
        except OSError:
            print(f"Отсутствует или недоступен · Ф-{record.id} · {key}")
            errors += 1
            continue
        if not valid:
            print(f"Не совпадает размер или SHA-256 · Ф-{record.id} · {key}")
            errors += 1
        else:
            print(
                f"Проверен Ф-{record.id} · {record.byte_size} байт · SHA-256 {record.sha256.hex()}"
            )
    for key in sorted(unknown):
        print(f"Нет записи в БД · {key!r}")
    print(
        f"Записей {len(inventory)} · без связей {unlinked} · ошибок {errors} · лишних объектов {len(unknown)}"
    )
    return not errors and not unknown


async def audit() -> bool:
    async with session_factory.begin() as session:
        inventory = await RevisionRepository(session).inventory()
    return await asyncio.to_thread(verify, settings.storage_root, inventory)


async def main() -> None:
    try:
        if not await audit():
            raise SystemExit("Хранилище требует проверки.")
    except (OSError, SQLAlchemyError):
        raise SystemExit("Не удалось прочитать базу или каталог документов.") from None
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
