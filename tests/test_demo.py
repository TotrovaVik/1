import os
from contextlib import AsyncExitStack
from pathlib import Path
from shutil import copytree
from uuid import uuid4

import pytest
from pydantic import PostgresDsn
from sqlalchemy import func, select

from app.projects.models import Project
from app.reviews.models import ReviewCycle, ReviewTask
from app.revisions.models import File, Revision, RevisionNote
from app.users.models import User, UserSession
from tests.helpers import create, documents, draft_data, pdf, upload

MODEL = Path(__file__).resolve().parents[1] / "demo/model.toml"


@pytest.mark.parametrize(
    "mode,host,database",
    [
        ("off", "db:5432", "vkr_demo_snapshot"),
        ("snapshot", "db:5432", "app_db"),
        ("snapshot", "db:5432", "vkr_demo_full"),
        ("snapshot", "127.0.0.1:5433", "vkr_demo_snapshot"),
        ("snapshot", "remote.invalid:5432", "vkr_demo_snapshot"),
        ("snapshot", "db:5432", "vkr_demo_snapshot?host=remote.invalid"),
    ],
)
async def test_demo_refuses_before_connect(store, monkeypatch, mode, host, database):
    from app import demo
    from app.core.config import settings

    monkeypatch.setattr(settings, "demo_mode", mode)
    url = PostgresDsn(f"postgresql+asyncpg://vkr_demo:dummy@{host}/{database}")
    monkeypatch.setattr(settings, "database_url", url)
    monkeypatch.setattr(demo, "session_factory", None)
    with pytest.raises(demo.DemoError):
        await demo.initialize("snapshot")
    assert not list(store.iterdir())


def test_demo_model_and_credentials(store, tmp_path):
    from app import demo

    data = demo.read_example(MODEL)
    assert len(data.accounts) == 7 and len(data.documents) == 3
    assert [e.cycle + 1 for e in data.events if e.operation == "answer"] == [2, 2, 3, 3]
    assert len([e for e in data.events if e.at <= data.stop_after]) == 11
    path = tmp_path / "credentials.tsv"
    demo.write_accounts(path, data)
    assert os.stat(path).st_mode & 0o777 == 0o600
    pairs = dict(line.split("\t") for line in path.read_text().splitlines())
    assert len(set(pairs.values())) == 7 and min(map(len, pairs.values())) >= 30
    with pytest.raises(FileExistsError):
        demo.write_accounts(path, demo.read_example(MODEL))
    assert dict(line.split("\t") for line in path.read_text().splitlines()) == pairs


def test_demo_preflight(store, tmp_path):
    from app.demo_data import read_example

    root = copytree(MODEL.parent, tmp_path / "copy")
    model = root / "model.toml"
    original = model.read_text()
    for before, after in [
        ("r1/ТЗ.pdf", "r1/отсутствует.pdf"),
        ("r1/ТЗ.pdf", str((root / "r1/ТЗ.pdf").resolve())),
        ("13:05:00", "09:05:00"),
        ("13:30:00", "13:10:00"),
        ('by = "data"', 'by = "outsider"'),
        ('login = "morozova"', 'login = "Sokolov"'),
        ('decision = "return"', 'decision = "agree"'),
    ]:
        assert before in original
        model.write_text(original.replace(before, after, 1))
        with pytest.raises((ValueError, FileNotFoundError)):
            read_example(model)
    with pytest.raises(FileNotFoundError):
        read_example(root / "нет.toml")


@pytest.mark.parametrize("mode", ["snapshot", "full", "failure"])
async def test_demo_workflow(test_session_factory, store, monkeypatch, mode):
    from app import demo
    from app.files import storage

    example = demo.read_example(MODEL)
    if mode == "failure":

        async def fail(*args, **kwargs):
            assert len([p for p in store.iterdir() if p.suffix != ".part"]) == 3
            raise demo.DemoError("Прервано перед решением")

        monkeypatch.setattr(demo.reviews, "decide", fail)

    async def populate():
        async with AsyncExitStack() as stack:
            uploads = {}
            for key, (path, _) in example.documents.items():
                with path.open("rb") as stream:
                    uploads[key] = await stack.enter_async_context(
                        storage.stage(stream, path.name)
                    )
            async with test_session_factory.begin() as s:
                return await demo.play(
                    s, example, uploads, mode if mode != "failure" else "full"
                )

    if mode == "failure":
        with pytest.raises(demo.DemoError, match="Прервано"):
            await populate()
        async with test_session_factory() as s:
            for model in (
                User,
                UserSession,
                Project,
                ReviewCycle,
                Revision,
                RevisionNote,
                ReviewTask,
                File,
            ):
                assert await s.scalar(select(func.count()).select_from(model)) == 0
        assert not list(store.iterdir())
        return

    card = await populate()
    assert card.progress == (
        "Получен 1 ответ из 2" if mode == "snapshot" else "Получено 2 ответа из 2"
    )
    async with test_session_factory() as s:
        for model, expected in [
            (User, 7),
            (UserSession, 0),
            (Project, 1),
            (ReviewCycle, 3),
            (Revision, 2),
            (RevisionNote, 1),
            (ReviewTask, 6),
            (File, 3),
        ]:
            assert await s.scalar(select(func.count()).select_from(model)) == expected
        history = (
            await s.scalars(select(ReviewCycle).order_by(ReviewCycle.number))
        ).all()
        assert [c.state for c in history] == [
            "withdrawn",
            "returned_by_developer",
            "technical" if mode == "snapshot" else "approved",
        ]
        late = (
            await s.scalars(
                select(ReviewTask).where(
                    ReviewTask.answered_at.is_not(None),
                    ReviewTask.revoked_at.is_not(None),
                )
            )
        ).one()
        assert late.cycle_id == history[1].id
        assert (
            late.revoked_at
            == history[1].finished_at
            < history[2].started_at
            < late.answered_at
            < late.due_at
        )
        assert len({c.revision_id for c in history}) == 2
        if mode == "snapshot":
            assert (
                max(
                    await s.scalars(
                        select(ReviewTask.answered_at).where(
                            ReviewTask.answered_at.is_not(None)
                        )
                    )
                )
                == example.stop_after
            )
        else:
            assert history[-1].finished_at == example.events[-1].at


async def test_audit_distinguishes_unlinked_and_corrupt(
    client, team, test_session_factory, store, capsys
):
    from app.files.audit import verify
    from app.revisions.repository import RevisionRepository

    url = await create(client)
    assert (await upload(client, url)).status_code == 303
    assert (await upload(client, url, "spec", "ТЗ.pdf")).status_code == 303
    page = await client.get(url)
    [_, (_, fid)] = documents(page)
    assert (
        await client.post(f"{url}/draft/files/{fid}/remove", data=draft_data(page))
    ).status_code == 303
    async with test_session_factory() as s:
        records = await RevisionRepository(s).inventory()
    assert len(records) == 2 and [linked for _, linked in records] == [True, False]
    assert not verify(store / "missing", [])
    assert verify(store, records)
    output = capsys.readouterr().out
    assert f"Без связи с комплектом · Ф-{fid}" in output
    assert "Нет записи в БД" not in output
    first, second = [store / str(row.storage_key) for row, _ in records]
    first.unlink()
    second.write_bytes(b"x" * second.stat().st_size)
    extra = store / str(uuid4())
    extra.write_bytes(pdf("Лишний"))
    assert not verify(store, records)
    report = capsys.readouterr().out
    assert "ошибок 2 · лишних объектов 1" in report
    assert "Отсутствует" in report and "Не совпадает размер или SHA-256" in report
    assert (
        extra.name in report
        and extra.exists()
        and second.exists()
        and not first.exists()
    )
