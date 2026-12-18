"""Два реальных HTTP-запроса, разные соединения и независимый наблюдатель."""

import asyncio
from dataclasses import dataclass
from uuid import uuid4

import pytest
from alembic import command
from fastapi import Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, select, text

from app.projects.models import Project
from app.reviews.models import ReviewCycle, ReviewTask
from app.revisions.models import File, Revision, RevisionFile, RevisionNote
from app.users.models import User, UserSession
from tests.helpers import (
    close_data,
    create,
    documents,
    draft_data,
    hidden,
    note_data,
    pdf,
    ready,
    reply,
    sign_as,
    upload,
)
from tests.test_migrations import migrate
from tests.test_transactions import backend_pid, wait_for_lock


@pytest.fixture
async def test_session_factory(independent_sessions, test_engine):
    # Изолируем все зафиксированные данные, в том числе единственную роль head.
    schema = "race_" + uuid4().hex
    async with test_engine.begin() as conn:
        await conn.execute(text(f"CREATE SCHEMA {schema}"))
        await conn.execute(text(f"SET LOCAL search_path TO {schema}"))
        await conn.run_sync(migrate, command.upgrade, "head")
    try:
        independent_sessions.configure(
            bind=test_engine.execution_options(schema_translate_map={None: schema})
        )
        yield independent_sessions
    finally:
        async with test_engine.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))


@pytest.fixture
async def observer(test_session_factory):
    async with test_session_factory() as session:
        await backend_pid(session)
        yield session


@dataclass
class Post:
    who: str
    path: str
    data: dict

    async def send(self, team, side="single"):
        from app.core.web import csrf_token
        from app.main import app

        token = team[self.who]
        cookie = "login_nonce" if self.path == "/login" else "session"
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
            cookies={cookie: token},
            headers={"x-test-side": side},
        ) as client:
            return await client.post(
                self.path, data=self.data | dict(csrf=csrf_token(token))
            )


@pytest.fixture
def race(team, test_session_factory, observer, monkeypatch):
    from app.db.session import get_session
    from app.main import app

    async def run(first: Post, second: Post, *, independent=False, while_blocked=None):
        pending = asyncio.Event()
        release = asyncio.Event()
        second_started = asyncio.Event()
        pids = {}

        async def hold(_driver):
            pending.set()
            await release.wait()

        async def sessions(request: Request):
            side = request.headers["x-test-side"]
            async with test_session_factory() as session:

                @event.listens_for(session.sync_session, "after_begin")
                def remember_pid(_, txn, conn):
                    pids[side] = conn.connection.driver_connection.get_server_pid()
                    if side == "second":
                        second_started.set()

                if side == "first":
                    # Оставляем блокировки первой команды до подтверждённого
                    # ожидания второй. COMMIT выполняет сама зависимость FastAPI.
                    @event.listens_for(session.sync_session, "before_commit")
                    def before_commit(s):
                        s.flush()
                        s.connection().connection.run_async(hold)
                else:
                    await pending.wait()
                yield session

        with monkeypatch.context() as patch:
            patch.setitem(app.dependency_overrides, get_session, sessions)
            async with asyncio.timeout(12), asyncio.TaskGroup() as group:
                winner = group.create_task(first.send(team, "first"))
                waiter = group.create_task(second.send(team, "second"))
                await second_started.wait()
                assert len({*pids.values(), await backend_pid(observer)}) == 3
                if independent:
                    await waiter
                    assert not winner.done()
                else:
                    await wait_for_lock(observer, pids["first"], pids["second"], waiter)
                    if while_blocked:
                        await while_blocked()
                release.set()
        observer.expire_all()
        return winner.result(), waiter.result()

    return run


def answer(task, who="developer", decision="agree", body="Проверено"):
    return Post(who, f"/tasks/{task}/answer", dict(decision=decision, answer_text=body))


def cycle_post(cid, action):
    if action in ("return", "approve"):
        return Post(
            "head",
            f"/cycles/{cid}/decide",
            dict(decision=action, resolution="Решение " + action),
        )
    return Post(
        "manager",
        f"/cycles/{cid}/{action}",
        dict(reason="Отзыв") if action == "withdraw" else {},
    )


def closing(url, page):
    return Post("manager", url + "/close", close_data(page) | dict(reason="Остановка"))


async def cycle_tasks(observer):
    cycle = (await observer.scalars(select(ReviewCycle))).one()
    tasks = (await observer.scalars(select(ReviewTask).order_by(ReviewTask.id))).all()
    return cycle, tasks


@pytest.mark.parametrize(
    "one,two",
    [
        ("agree", "agree"),
        ("return", "return"),
        ("agree", "return"),
        ("return", "agree"),
    ],
)
async def test_concurrent_answers(client, team, observer, race, one, two):
    _, [a, b] = await ready(client, (-4, -5))
    first = answer(a, decision=one, body="Первый")
    second = answer(b, "second", two, "Второй")
    results = await race(first, second)
    assert [r.status_code for r in results] == [303, 303]
    cycle, [x, y] = await cycle_tasks(observer)
    assert (x.decision, y.decision) == (one, two)
    assert x.revoked_at is None and x.answered_at <= y.answered_at
    if one == two == "agree":
        assert cycle.state == "approval" and cycle.submitted_at == y.answered_at
        assert cycle.finished_at is y.revoked_at is None
    else:
        assert cycle.state == "returned_by_developer" and cycle.submitted_at is None
        assert cycle.finished_at == (x if one == "return" else y).answered_at
        assert y.revoked_at == (x.answered_at if one == "return" else None)
    before = (cycle.submitted_at, cycle.finished_at, x.answered_at, y.answered_at)
    for post in (first, second):
        assert (await post.send(team)).status_code == 303
    observer.expire_all()
    cycle, [x, y] = await cycle_tasks(observer)
    assert before == (
        cycle.submitted_at,
        cycle.finished_at,
        x.answered_at,
        y.answered_at,
    )


@pytest.mark.parametrize(
    "one,two,expected",
    [
        ("agree", "agree", 303),
        ("return", "return", 303),
        ("agree", "return", 409),
        ("return", "agree", 409),
    ],
)
async def test_same_task(client, team, observer, race, one, two, expected):
    _, [t] = await ready(client)
    first, second = await race(answer(t, decision=one), answer(t, decision=two))
    assert (first.status_code, second.status_code) == (303, expected)
    cycle, [task] = await cycle_tasks(observer)
    assert task.decision == one and task.revoked_at is None
    assert (cycle.submitted_at or cycle.finished_at) == task.answered_at
    assert cycle.state == ("approval" if one == "agree" else "returned_by_developer")


@pytest.mark.parametrize(
    "one,two",
    [
        ("withdraw", "approve"),
        ("approve", "withdraw"),
        ("close", "approve"),
        ("approve", "close"),
        ("return", "withdraw"),
        ("withdraw", "return"),
        ("return", "approve"),
        ("approve", "return"),
    ],
)
async def test_approval_decisions(client, team, observer, race, one, two):
    url, [t] = await ready(client)
    assert (await reply(client, team, t)).status_code == 303
    await sign_as(client, team, "manager")
    page = await client.get(url)
    cid = close_data(page)["cycle_id"]

    def post(action):
        return closing(url, page) if action == "close" else cycle_post(cid, action)

    a, b = await race(post(one), post(two))
    assert (a.status_code, b.status_code) == (303, 409)
    project = (await observer.scalars(select(Project))).one()
    cycle, [task] = await cycle_tasks(observer)
    assert cycle.submitted_at == task.answered_at <= cycle.finished_at
    assert (project.closed_at is not None) == (one == "close")
    assert (
        cycle.state
        == {
            "withdraw": "withdrawn",
            "close": "stopped",
            "approve": "approved",
            "return": "returned_by_head",
        }[one]
    )
    if one == "close":
        assert (
            project.closed_at == cycle.finished_at
            and project.close_reason == "Остановка"
        )
        assert cycle.actor_id is cycle.resolution is None
    elif one == "withdraw":
        assert cycle.actor_id == -1 and cycle.resolution == "Отзыв"
    else:
        assert cycle.actor_id == -3 and cycle.resolution == "Решение " + one


def disable():
    return Post("head", "/users/-4/disable", {})


@pytest.mark.parametrize(
    "one,two,code",
    [
        ("start", "start", 409),
        ("start", "save", 409),
        ("save", "start", 409),
        ("disable", "start", 422),
        ("start", "disable", 303),
    ],
)
async def test_launch(client, team, observer, race, one, two, code):
    url, [t] = await ready(client, launch=False)
    page = await client.get(url)
    data = draft_data(page)
    posts = {
        "start": Post("manager", url + "/draft/start", data),
        "save": Post("manager", url + "/draft", data | dict(name="Новые условия")),
        "disable": disable(),
    }
    a, b = await race(posts[one], posts[two])
    assert (a.status_code, b.status_code) == (303, code)
    cycle, [task] = await cycle_tasks(observer)
    project = (await observer.scalars(select(Project))).one()
    revision = (await observer.scalars(select(Revision))).one()
    developer = await observer.get(User, -4)
    assert developer.is_active == ("disable" not in (one, two))
    assert project.draft_version == int(data["draft_version"]) + (one == "save")
    assert project.name == ("Новые условия" if one == "save" else "Проверка условий")
    assert task.id == t and task.developer_id == -4 and task.revoked_at is None
    if one == "start":
        assert cycle.state == "technical" and cycle.number == revision.number == 1
        assert cycle.started_at == revision.fixed_at
    else:
        assert cycle.state == "draft" and cycle.number is revision.number is None
        assert cycle.started_at is revision.fixed_at is None


async def test_independent_projects_of_one_owner(client, team, observer, race):
    a = await create(client)
    b = await create(client)
    one = Post(
        "manager", a + "/draft", draft_data(await client.get(a)) | dict(name="А")
    )
    two = Post(
        "manager", b + "/draft", draft_data(await client.get(b)) | dict(name="Б")
    )
    results = await race(one, two, independent=True)
    assert [r.status_code for r in results] == [303, 303]
    assert (
        await observer.execute(
            select(Project.name, Project.draft_version).order_by(Project.id)
        )
    ).all() == [("А", 2), ("Б", 2)]


@pytest.mark.parametrize("early", [True, False])
@pytest.mark.parametrize(
    "action,participants", [("withdraw", 1), ("close", 1), ("close", 2)]
)
async def test_answer_vs_finish(
    client, team, observer, race, action, participants, early
):
    url, ids = await ready(client, (-4, -5)[:participants])
    page = await client.get(url)
    finish = (
        closing(url, page)
        if action == "close"
        else cycle_post(close_data(page)["cycle_id"], action)
    )
    agree = answer(ids[0])
    a, b = await race(agree, finish) if early else await race(finish, agree)
    stale = early and participants == 1 and action == "close"
    assert (a.status_code, b.status_code) == (303, 409 if stale else 303)
    cycle, tasks = await cycle_tasks(observer)
    assert len(tasks) == participants
    assert (tasks[0].revoked_at is None) == early and tasks[0].decision == "agree"
    assert cycle.submitted_at == (
        tasks[0].answered_at if early and participants == 1 else None
    )
    if stale:
        assert cycle.state == "approval" and cycle.finished_at is None
    else:
        assert cycle.state == ("stopped" if action == "close" else "withdrawn")
        assert cycle.finished_at is not None
        if not early:
            assert tasks[0].revoked_at == cycle.finished_at <= tasks[0].answered_at
        if participants == 2:
            assert (
                tasks[1].revoked_at == cycle.finished_at and tasks[1].decision is None
            )


async def test_two_repeats(client, team, observer, race):
    url, ids = await ready(client, (-4, -5))
    cid = close_data(await client.get(url))["cycle_id"]
    assert (await cycle_post(cid, "withdraw").send(team)).status_code == 303
    post = cycle_post(cid, "repeat")
    a, b = await race(post, post)
    assert (a.status_code, b.status_code) == (303, 409)
    old, draft = (
        await observer.scalars(select(ReviewCycle).order_by(ReviewCycle.id))
    ).all()
    assert old.state == "withdrawn" and draft.state == "draft"
    assert old.revision_id != draft.revision_id and draft.started_at is None
    revisions = (await observer.scalars(select(Revision).order_by(Revision.id))).all()
    assert [r.number for r in revisions] == [1, None]
    files = (await observer.scalars(select(RevisionFile.file_id))).all()
    assert len(files) == 2 and len(set(files)) == 1
    tasks = (await observer.scalars(select(ReviewTask).order_by(ReviewTask.id))).all()
    assert len(tasks) == 4 and [t.id for t in tasks[:2]] == ids
    assert all(t.cycle_id == draft.id and t.revoked_at is None for t in tasks[2:])


@pytest.mark.parametrize("how", ["disable", "logout", "expire"])
async def test_lost_session_while_blocked(
    client, team, observer, race, how, test_session_factory
):
    from app.users import service

    url, [a, b] = await ready(client, (-4, -5))
    assert (await reply(client, team, b, "second")).status_code == 303
    await sign_as(client, team, "manager")
    page = await client.get(url)
    rid = documents(page)[0][0]
    note = Post(
        "manager", f"/revisions/{rid}/notes", note_data(page, "Пока идёт проверка")
    )

    async def lose_access():
        if how == "expire":
            async with test_session_factory.begin() as s:
                row = await s.get(UserSession, service.token_digest(team["developer"]))
                row.expires_at = service.session_now()
        else:
            action = disable() if how == "disable" else Post("developer", "/logout", {})
            assert (await action.send(team)).status_code == 303

    saved, refused = await race(note, answer(a), while_blocked=lose_access)
    assert saved.status_code == refused.status_code == 303
    assert refused.headers["location"].endswith("/login")
    assert (
        await observer.scalars(select(RevisionNote))
    ).one().body == "Пока идёт проверка"
    cycle, [first, second] = await cycle_tasks(observer)
    assert (
        cycle.state == "technical"
        and first.answered_at is None
        and second.decision == "agree"
    )


@pytest.mark.parametrize("login_first", [False, True])
async def test_login_and_disable(
    client, team, observer, race, test_session_factory, login_first
):
    from argon2 import PasswordHasher

    password = uuid4().hex
    async with test_session_factory.begin() as s:
        developer = await s.get(User, -4)
        developer.password_hash = PasswordHasher().hash(password)
    login = Post("developer", "/login", dict(login="developer", password=password))
    if login_first:
        result, off = await race(login, disable())
    else:
        off, result = await race(disable(), login)
    assert off.status_code == 303
    assert result.status_code == (303 if login_first else 401)
    assert not (await observer.get(User, -4)).is_active
    assert (
        await observer.scalar(select(UserSession).where(UserSession.user_id == -4))
    ) is None
    if login_first:
        client.cookies.set("session", result.cookies["session"])
        denied = await client.get("/tasks")
        assert denied.status_code == 303 and denied.headers["location"].endswith(
            "/login"
        )


@pytest.mark.parametrize("notes", [True, False])
async def test_form_collision_and_author_scope(client, team, observer, race, notes):
    if notes:
        url, _ = await ready(client)
        page = await client.get(url)
        path = f"/revisions/{documents(page)[0][0]}/notes"
        fields = note_data(page, "Встреча")
        model = RevisionNote
    else:
        path = "/projects"
        fields = hidden(await client.get(path)) | dict(name="Только своё")
        model = Project
    post = Post("manager", path, fields)
    first, second = await race(post, post)
    assert (first.status_code, second.status_code) == (303, 409)
    assert first.headers["location"] in second.text
    result = (await observer.scalars(select(model))).one()
    assert str(result.form_id) == fields["form_id"]
    another = await Post("other", path, fields).send(team)
    assert another.status_code == (404 if notes else 303)
    assert first.headers["location"] not in another.text
    if not notes:
        assert another.headers["location"] != first.headers["location"]
        assert set(await observer.scalars(select(Project.owner_id))) == {-1, -2}


@pytest.mark.parametrize("concurrent", ["save", "start", "close", "logout"])
async def test_upload_rechecks_after_staging(
    client, team, observer, monkeypatch, store, concurrent
):
    from contextlib import asynccontextmanager

    from app.files import storage

    url, _ = await ready(client, launch=False)
    page = await client.get(url)
    original = documents(page)
    data = draft_data(page)
    before = set(store.iterdir())
    opened, resume = asyncio.Event(), asyncio.Event()
    real_stage = storage.stage

    @asynccontextmanager
    async def stage(*args):
        async with real_stage(*args) as item:
            assert item.temp.exists() and not item.path.exists()
            opened.set()
            await resume.wait()
            yield item

    monkeypatch.setattr(storage, "stage", stage)
    async with asyncio.timeout(12), asyncio.TaskGroup() as group:
        slow = group.create_task(upload(client, url, "spec", "ТЗ.pdf", data=data))
        await opened.wait()
        edit = {
            "save": Post("manager", url + "/draft", data | dict(name="Новое имя")),
            "start": Post("manager", url + "/draft/start", data),
            "close": closing(url, page),
            "logout": Post("manager", "/logout", {}),
        }[concurrent]
        assert (await edit.send(team)).status_code == 303
        resume.set()
    if concurrent == "logout":
        assert slow.result().status_code == 303 and slow.result().headers[
            "location"
        ].endswith("/login")
    else:
        assert slow.result().status_code == 409
    assert set(store.iterdir()) == before
    assert (
        await observer.execute(select(RevisionFile.revision_id, RevisionFile.file_id))
    ).all() == original
    assert (await observer.scalars(select(File.id))).all() == [original[0][1]]
    assert await observer.scalar(select(Project.draft_version)) == int(
        data["draft_version"]
    ) + (concurrent == "save")
    assert await observer.scalar(select(ReviewCycle.state)) == {
        "close": "stopped",
        "start": "technical",
    }.get(concurrent, "draft")


@pytest.mark.parametrize("committed", [False, True])
async def test_upload_unknown_commit(
    client, team, observer, monkeypatch, store, committed
):
    from sqlalchemy.exc import DBAPIError
    from sqlalchemy.ext.asyncio import AsyncSessionTransaction

    url = await create(client)
    data = draft_data(await client.get(url))
    content = pdf("Подтверждение потеряно")
    exit_tx = AsyncSessionTransaction.__aexit__
    failures = []

    async def lose_acknowledgement(tx, kind, value, tb):
        # Пропускаем предварительную авторизацию. Внешне обе потери
        # подтверждения одинаковы, реальный исход виден из другой сессии.
        if kind is not None or not list(store.glob("*.part")):
            return await exit_tx(tx, kind, value, tb)
        [key] = [p for p in store.iterdir() if p.suffix != ".part"]
        assert key.read_bytes() == content
        failures.append(key)
        lost = ConnectionError("нет подтверждения")
        if committed:
            await exit_tx(tx, None, None, None)
        else:
            await exit_tx(tx, type(lost), lost, None)
        raise DBAPIError("COMMIT", None, lost, connection_invalidated=True)

    with monkeypatch.context() as patch:
        patch.setattr(AsyncSessionTransaction, "__aexit__", lose_acknowledgement)
        r = await upload(client, url, content=content, data=data)
    assert r.status_code == 503 and "Обновите карточку" in r.text
    assert len(failures) == 1 and list(store.iterdir()) == failures
    assert failures[0].name not in r.text
    keys = {str(k) for k in await observer.scalars(select(File.storage_key))}
    assert keys == ({failures[0].name} if committed else set())
    assert failures[0].read_bytes() == content
    assert await observer.scalar(select(Project.draft_version)) == 1 + committed
    assert len(documents(await client.get(url))) == int(committed)


async def test_consistent_read_during_last_answer(client, team, observer, monkeypatch):
    from app.projects.repository import ProjectRepository

    url, [a, b] = await ready(client, (-4, -5))
    assert (await answer(a).send(team)).status_code == 303
    reached, resume = asyncio.Event(), asyncio.Event()
    real_cards = ProjectRepository.cards
    real_lock = ProjectRepository.lock
    pids = {await backend_pid(observer)}

    async def pause_read(repo, **kw):
        cards = await real_cards(repo, **kw)
        pids.add(await backend_pid(repo._session))
        isolation = await repo._session.scalar(text("SHOW transaction_isolation"))
        assert isolation == "repeatable read"
        reached.set()
        await resume.wait()
        return cards

    async def record_writer(repo, *args):
        project = await real_lock(repo, *args)
        pids.add(await backend_pid(repo._session))
        assert (
            await repo._session.scalar(text("SHOW transaction_isolation"))
            == "read committed"
        )
        return project

    with monkeypatch.context() as patch:
        patch.setattr(ProjectRepository, "cards", pause_read)
        patch.setattr(ProjectRepository, "lock", record_writer)
        async with asyncio.timeout(12), asyncio.TaskGroup() as group:
            read = group.create_task(client.get(url))
            await reached.wait()
            assert (
                await answer(b, "second", body="Последний ответ").send(team)
            ).status_code == 303
            resume.set()
    assert len(pids) == 3
    before = read.result().text
    assert "Получен 1 ответ из 2" in before and "Техническая проверка" in before
    assert "Передано на утверждение" not in before and "Последний ответ" not in before
    after = (await client.get(url)).text
    assert "Получено 2 ответа из 2" in after and "На утверждении" in after
    assert "Передано на утверждение" in after and "Последний ответ" in after
    cycle, tasks = await cycle_tasks(observer)
    assert cycle.state == "approval" and all(t.answered_at for t in tasks)


async def test_file_rollback_known_at_commit(
    client, team, observer, monkeypatch, store
):
    from sqlalchemy.exc import IntegrityError

    from app.revisions.repository import RevisionRepository

    url = await create(client)
    assert (await upload(client, url)).status_code == 303
    card = await client.get(url)
    [(_, fid)] = documents(card)
    [original] = store.iterdir()
    register = RevisionRepository.register

    async def defer_conflict(repo, *args):
        new_id = await register(repo, *args)
        await repo._session.execute(
            text("""
            CREATE TEMP TABLE file_probe (
                number integer CONSTRAINT uq_file_probe UNIQUE DEFERRABLE INITIALLY DEFERRED
            ) ON COMMIT DROP
        """)
        )
        await repo._session.execute(text("INSERT INTO file_probe VALUES(1),(1)"))
        return new_id

    with monkeypatch.context() as patch:
        patch.setattr(RevisionRepository, "register", defer_conflict)
        with pytest.raises(IntegrityError) as caught:
            await upload(client, url, replace=fid, content=pdf("Откат"))
    assert caught.value.orig.sqlstate == "23505"
    assert caught.value.orig.__cause__.constraint_name == "uq_file_probe"
    assert list(store.iterdir()) == [original] and original.read_bytes() == pdf()
    assert await observer.scalar(select(Project.draft_version)) == int(
        hidden(card)["draft_version"]
    )
    assert (await observer.scalars(select(File.id))).all() == [fid]
    assert (await observer.scalars(select(RevisionFile.file_id))).all() == [fid]


async def test_event_time_taken_after_lock(client, team, observer, race, at):
    from app.core.time import local

    at("2026-03-10T09:00")
    _, [a, b] = await ready(client, (-4, -5))
    at("2026-03-10T09:05")

    async def advance():
        at("2026-03-10T10:20")

    results = await race(answer(a), answer(b, "second"), while_blocked=advance)
    assert [r.status_code for r in results] == [303, 303]
    cycle, [x, y] = await cycle_tasks(observer)
    assert local(x.answered_at).strftime("%H:%M") == "09:05"
    assert local(y.answered_at).strftime("%H:%M") == "10:20"
    assert cycle.submitted_at == y.answered_at
