"""Чтение и проверка данных для двух состояний одного проекта."""

import secrets
import tomllib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from app.core.config import settings
from app.core.text import clean_text
from app.core.time import deadline
from app.files.storage import check_name
from app.projects.schemas import CreateProject
from app.reviews.models import Decision
from app.reviews.schemas import Answer, HeadDecision, Reason
from app.revisions.models import DocumentKind
from app.revisions.schemas import Note
from app.users.models import Role
from app.users.schemas import NewAccount, NewEmployee


@dataclass
class AssignmentInput:
    instruction: str
    due_at: datetime | None
    files: list[str]


@dataclass
class CycleInput:
    files: list[str]
    tasks: dict[str, AssignmentInput]


@dataclass
class Event:
    at: datetime
    cycle: int
    operation: str
    command: Reason | Note | HeadDecision | Answer | None = None
    by: str | None = None


@dataclass
class Example:
    project: CreateProject
    accounts: dict[str, NewAccount]
    documents: dict[str, tuple[Path, DocumentKind]]
    cycles: list[CycleInput]
    events: list[Event]
    stop_after: datetime


def _time(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError("Нужна дата со смещением")
    deadline(value)
    return value


def _accounts(people: dict) -> dict[str, NewAccount]:
    accounts = {}
    if people["owner"]["role"] != Role.MANAGER or people["head"]["role"] != Role.HEAD:
        raise ValueError("Проверьте роли")
    for alias, person in people.items():
        fields = dict(person)
        if alias == "head":
            del fields["role"]
        model = NewAccount if alias == "head" else NewEmployee
        item = model(**fields, password=secrets.token_urlsafe(24))
        if not item.login.isprintable() or "\t" in item.login:
            raise ValueError("Проверьте логин")
        accounts[alias] = item
    if len({a.login for a in accounts.values()}) != len(accounts):
        raise ValueError("Логины совпали")
    return accounts


def _documents(files: dict, root: Path) -> dict[str, tuple[Path, DocumentKind]]:
    result = {}
    for alias, item in files.items():
        relative = Path(item["path"])
        path = (root / relative).resolve(strict=True)
        if (
            relative.is_absolute()
            or ".." in relative.parts
            or not path.is_relative_to(root)
            or not path.is_file()
        ):
            raise ValueError("Проверьте путь к PDF")
        check_name(path.name)
        if (
            path.suffix.lower() != ".pdf"
            or not 0 < path.stat().st_size <= settings.upload_limit
        ):
            raise ValueError("Проверьте документ")
        result[alias] = (path, DocumentKind(item["kind"]))
    return result


def read_example(path: Path) -> Example:
    with path.open("rb") as stream:
        raw = tomllib.load(stream)
    info = raw["demo"]
    project = CreateProject(
        name=info["project"], customer_name=info["customer"], form_id=uuid4()
    )
    if (
        not project.name
        or not project.customer_name
        or info["timezone"] != settings.timezone.key
    ):
        raise ValueError("Проверьте проект и часовой пояс")
    stop = _time(info["stop_after"])
    people = raw["users"]
    accounts = _accounts(people)
    files = _documents(raw["files"], path.resolve().parent)
    cycles, events = [], []
    used = set()
    for i, cycle in enumerate(raw["cycles"]):
        bundle = cycle["files"]
        kinds = [files[key][1] for key in bundle]
        if sorted(kinds) != [DocumentKind.CONTRACT, DocumentKind.SPEC]:
            raise ValueError("Проверьте комплект")
        used.update(bundle)
        prepare, start = _time(cycle["prepare_at"]), _time(cycle["start"])
        if prepare >= start:
            raise ValueError("Некорректное время подготовки")
        events.extend([Event(prepare, i, "prepare"), Event(start, i, "start")])
        tasks = {}
        for who, item in cycle["tasks"].items():
            instruction = clean_text(item["instruction"])
            selection = item["files"]
            if (
                people[who]["role"] != Role.DEVELOPER
                or not instruction
                or not isinstance(selection, list)
                or len(set(selection)) != len(selection)
                or not set(selection) <= set(bundle)
            ):
                raise ValueError("Проверьте назначение")
            due = _time(item["due"]) if "due" in item else None
            tasks[who] = AssignmentInput(instruction, due, selection)
        cycles.append(CycleInput(bundle, tasks))
        for key in ("withdraw", "note", "approve"):
            if key not in cycle:
                continue
            item = cycle[key]
            if key == "withdraw":
                command = Reason(reason=item["reason"])
            elif key == "note":
                command = Note(form_id=uuid4(), body=item["body"])
            else:
                command = HeadDecision(decision="approve", resolution=item["reason"])
            events.append(Event(_time(item["at"]), i, key, command))
        answered = set()
        for row in cycle.get("answers", []):
            who = row["by"]
            if who not in tasks or who in answered:
                raise ValueError("Проверьте исполнителя ответа")
            answered.add(who)
            answer = Answer(decision=row["decision"], answer_text=row.get("text"))
            events.append(Event(_time(row["at"]), i, "answer", answer, who))
    events.sort(key=lambda e: e.at)
    # Один ответ за второй цикл должен прийти после запуска третьего.
    expected = [
        (0, "prepare"),
        (0, "start"),
        (0, "withdraw"),
        (1, "prepare"),
        (1, "start"),
        (1, "note"),
        (1, "answer"),
        (2, "prepare"),
        (2, "start"),
        (1, "answer"),
        (2, "answer"),
        (2, "answer"),
        (2, "approve"),
    ]
    if [(e.cycle, e.operation) for e in events] != expected:
        raise ValueError("Нарушен порядок событий в циклах согласования")
    if (
        len(accounts) != 7
        or len(files) != 3
        or used != set(files)
        or len(cycles[0].tasks) != 2
        or not all(c.tasks.keys() == cycles[0].tasks.keys() for c in cycles)
    ):
        raise ValueError("Проверьте состав сотрудников, файлов и назначений в примере")
    bundles = [{files[key][1]: key for key in c.files} for c in cycles]
    if bundles[0] != bundles[1] or bundles[0]["contract"] != bundles[2]["contract"]:
        raise ValueError("В третьем цикле заменяется только ТЗ")
    answers = [e for e in events if e.operation == "answer"]
    if [e.command.decision for e in answers] != [
        Decision.RETURN,
        Decision.AGREE,
        Decision.AGREE,
        Decision.AGREE,
    ] or not answers[-2].at <= stop < answers[-1].at:
        raise ValueError("Проверьте решения и время контрольного кадра")
    return Example(project, accounts, files, cycles, events, stop)
