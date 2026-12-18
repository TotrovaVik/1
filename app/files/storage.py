"""Закрытые объекты с непрозрачными именами. Авторизацию выполняет сценарий."""

import hashlib
import os
import re
import tempfile
import unicodedata
from collections.abc import AsyncIterator
from contextlib import ExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO
from uuid import UUID, uuid4
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from defusedxml.ElementTree import fromstring
from pypdf import PdfReader
from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.core.errors import InvalidDocument, StorageUnavailable, TooLarge

_CHUNK = 128 * 1024


def check_name(name: str) -> None:
    if (
        not name
        or name != name.strip()
        or len(name.encode()) > 255
        or Path(name).suffix.lower() not in {".pdf", ".docx"}
        or re.search(r'[\\/:"<>|?*]|%(?:[01][a-f0-9]|2f|5c|7f)', name, re.I)
        or any(unicodedata.category(char) in {"Cc", "Cf"} for char in name)
    ):
        raise InvalidDocument(
            "Выберите PDF или DOCX с обычным именем без пути и служебных символов."
        )


def _check_docx(file: BinaryIO) -> None:
    with ZipFile(file) as archive:
        entries = archive.infolist()
        names = {entry.filename for entry in entries}
        if (
            len(entries) > settings.docx_max_entries
            or len(entries) != len(names)
            or sum(entry.file_size for entry in entries) > settings.docx_unpacked_limit
            or any(
                entry.flag_bits & 1
                or entry.compress_type not in (ZIP_STORED, ZIP_DEFLATED)
                or ".." in Path(entry.filename).parts
                or entry.filename.startswith("/")
                or "\\" in entry.filename
                for entry in entries
            )
        ):
            raise InvalidDocument(
                "Структура DOCX или распакованный размер недопустимы."
            )

        def xml(name: str):
            if archive.getinfo(name).file_size > settings.docx_xml_limit:
                raise InvalidDocument("Слишком большой раздел XML в DOCX.")
            return fromstring(archive.read(name), forbid_dtd=True)

        types = xml("[Content_Types].xml")
        relations = xml("_rels/.rels")
        document = xml("word/document.xml")
        if (
            not any(
                item.get("PartName") == "/word/document.xml"
                and item.get("ContentType")
                == "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
                for item in types.findall(
                    "{http://schemas.openxmlformats.org/package/2006/content-types}Override"
                )
            )
            or not any(
                item.get("Type", "").endswith("/officeDocument")
                and item.get("Target", "").lstrip("/") == "word/document.xml"
                and item.get("TargetMode") != "External"
                for item in relations.findall(
                    "{http://schemas.openxmlformats.org/package/2006/relationships}Relationship"
                )
            )
            or document.tag
            not in {
                "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}document",
                "{http://purl.oclc.org/ooxml/wordprocessingml/main}document",
            }
            or document.find("{*}body") is None
            or archive.testzip() is not None
        ):
            raise InvalidDocument("Повреждён документ DOCX.")


def _check_structure(file: BinaryIO, name: str, size: int) -> None:
    file.seek(0)
    try:
        if name.lower().endswith(".pdf"):
            if not re.match(rb"%PDF-[12]\.\d", file.read(8)):
                raise InvalidDocument("У файла нет заголовка PDF.")
            file.seek(max(0, size - 1024))
            if not file.read().rstrip().endswith(b"%%EOF"):
                raise InvalidDocument("PDF загружен не полностью.")
            file.seek(0)
            reader = PdfReader(file, strict=True)
            if reader.is_encrypted or not reader.pages:
                raise InvalidDocument("Нужен незашифрованный PDF с содержимым.")
        else:
            _check_docx(file)
    except (OSError, InvalidDocument):
        raise
    except Exception as exc:
        # Парсеры ZIP, XML и PDF по-разному сигнализируют о повреждении структуры.
        raise InvalidDocument("Не удалось прочитать структуру PDF или DOCX.") from exc


@dataclass
class StagedFile:
    temp: Path
    name: str
    size: int
    digest: bytes
    key: UUID
    published: bool = False
    keep: bool = False

    @property
    def path(self) -> Path:
        return self.temp.parent / str(self.key)

    def publish(self) -> None:
        try:
            # Атомарно открываем второе имя на том же томе. Существующий ключ не затирается.
            os.link(self.temp, self.path)
            self.published = True
        except OSError as exc:
            raise StorageUnavailable from exc


def _copy(source: BinaryIO, target: BinaryIO, name: str) -> StagedFile:
    digest = hashlib.sha256()
    size = 0
    while chunk := source.read(_CHUNK):
        size += len(chunk)
        if size > settings.upload_limit:
            raise TooLarge
        target.write(chunk)
        digest.update(chunk)
    if not size:
        raise InvalidDocument("Файл пуст.")
    target.flush()
    _check_structure(target, name, size)
    os.fsync(target.fileno())
    return StagedFile(Path(target.name), name, size, digest.digest(), uuid4())


@asynccontextmanager
async def stage(source: BinaryIO, name: str) -> AsyncIterator[StagedFile]:
    check_name(name)
    try:
        settings.storage_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            dir=settings.storage_root, suffix=".part"
        ) as temp:
            item = await run_in_threadpool(_copy, source, temp, name)
            try:
                yield item
            finally:
                if item.published and not item.keep:
                    item.path.unlink(missing_ok=True)
    except OSError as exc:
        raise StorageUnavailable from exc


def matches_record(file: BinaryIO, size: int, digest: bytes) -> bool:
    return (
        os.fstat(file.fileno()).st_size == size
        and hashlib.file_digest(file, "sha256").digest() == digest
    )


def open_object(key: UUID, size: int, digest: bytes) -> BinaryIO:
    try:
        path = settings.storage_root / str(key)
        if path.is_symlink() or not path.is_file():
            raise StorageUnavailable
        # Отдаём тот же дескриптор, который проверили, без повторного открытия по пути.
        with ExitStack() as stack:
            file = stack.enter_context(path.open("rb"))
            if not matches_record(file, size, digest):
                raise StorageUnavailable
            file.seek(0)
            stack.pop_all()
            return file
    except OSError as exc:
        raise StorageUnavailable from exc


def check_available(objects: list[tuple[UUID, int, bytes]]) -> None:
    if not objects:
        raise StorageUnavailable
    for key, size, digest in objects:
        open_object(key, size, digest).close()
