import asyncio
from collections.abc import AsyncIterator
from typing import Annotated
from uuid import uuid4

import pytest
from fastapi import Depends, FastAPI, Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, event, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import ConflictError
from app.users.models import User
from app.users.repository import UserRepository
from app.users.schemas import Employee, UserRead
from app.users.service import list_users
from tests.conftest import checked_database_url

type Sessions = async_sessionmaker[AsyncSession]


def test_database_guard_without_connecting():
    base = "postgresql+asyncpg://test@127.0.0.1:55434/app_test_db"
    for port in ("55434", "5434", "5432"):
        url = base.replace("55434", port)
        assert checked_database_url(url) == url
    for invalid in (
        None,
        "",
        base.replace("55434", "invalid"),
        base.replace("55434", "5433"),
        base.replace("app_test_db", "example_db"),
        base.replace("test@", "other@"),
        base.replace("+asyncpg", ""),
        base.replace("127.0.0.1", "example.invalid"),
        base + "?host=example.invalid",
        base + "?port=5433",
        base + "?database=example_db",
    ):
        with pytest.raises(pytest.fail.Exception):
            checked_database_url(invalid)


@pytest.fixture
def probe_app(independent_sessions: Sessions) -> FastAPI:
    from app.db.session import get_session
    from app.main import app

    # Тестовые команды недоступны в рабочем приложении.
    probe = FastAPI(debug=app.debug, exception_handlers=app.exception_handlers)

    async def override_session() -> AsyncIterator[AsyncSession]:
        async with independent_sessions() as session:
            yield session

    probe.dependency_overrides[get_session] = override_session
    return probe


@pytest.fixture
async def inserted_ids(independent_sessions: Sessions) -> AsyncIterator[list[int]]:
    ids: list[int] = []
    try:
        yield ids
    finally:
        if ids:
            async with independent_sessions.begin() as session:
                await session.execute(delete(User).where(User.id.in_(ids)))


async def backend_pid(session: AsyncSession) -> int:
    return (await session.execute(text("SELECT pg_backend_pid()"))).scalar_one()


async def test_read_and_two_writes_share_one_transaction(
    probe_app: FastAPI, independent_sessions: Sessions, inserted_ids: list[int]
) -> None:
    from app.db.session import TxDep

    commits = []
    writers = []

    async def read_first(session: TxDep) -> AsyncSession:
        assert session.in_transaction()
        writers.append(await backend_pid(session))
        event.listen(session.sync_session, "after_commit", commits.append)
        return session

    @probe_app.post("/pair")
    async def write_pair(
        previous: Annotated[AsyncSession, Depends(read_first)],
        session: TxDep,
        fail: bool,
    ) -> list[UserRead]:
        assert previous is session
        users = UserRepository(session)
        for name in ("Анна", "Борис"):
            user = User(name=name, login=uuid4().hex, role="developer", is_active=False)
            await users.add(user)
            inserted_ids.append(user.id)
            if fail:
                raise ConflictError("Запись отменена")
        viewer = Employee(id=0, name="Тест", login="test", role="head", is_active=True)
        result = await list_users(users, viewer)
        assert all(isinstance(item, UserRead) for item in result)
        session.expire_all()
        return result

    async with (
        independent_sessions() as observer,
        AsyncClient(
            transport=ASGITransport(app=probe_app), base_url="http://test"
        ) as client,
    ):
        observer_pid = await backend_pid(observer)
        failed = await client.post("/pair?fail=true")
        assert failed.status_code == 409
        assert failed.json() == {"detail": "Запись отменена"}
        assert len(inserted_ids) == 1
        assert await UserRepository(observer).get_for_update(inserted_ids[0]) is None
        assert not commits

        success = await client.post("/pair?fail=false")
        assert success.status_code == 200
        assert len(commits) == 1
        assert len(writers) == 2 and observer_pid not in writers
        rows = await observer.execute(
            select(User.id, User.name)
            .where(User.id.in_(inserted_ids))
            .order_by(User.id)
        )
        expected = [(inserted_ids[1], "Анна"), (inserted_ids[2], "Борис")]
        assert rows.all() == expected
        assert [item for item in success.json() if item["id"] in inserted_ids] == [
            {"id": user_id, "name": name} for user_id, name in expected
        ]


async def test_deferred_constraint_checked_before_response(probe_app: FastAPI) -> None:
    from app.db.session import TxDep

    prepared = []

    @probe_app.post("/commit")
    async def prepare(request: Request, session: TxDep, value: int, known: bool = True):
        if known:
            request.state.unique_conflicts = {"uq_probe": "Повтор значения"}
        await session.execute(
            text("""
            CREATE TEMP TABLE probe (
                value integer CONSTRAINT uq_probe UNIQUE DEFERRABLE INITIALLY DEFERRED
            ) ON COMMIT DROP
        """)
        )
        await session.execute(
            text("INSERT INTO probe VALUES (1), (:value)"), {"value": value}
        )
        prepared.append(value)
        return {"value": value}

    async with AsyncClient(
        transport=ASGITransport(app=probe_app), base_url="http://test"
    ) as client:
        assert (await client.post("/commit?value=2")).status_code == 200
        conflict = await client.post("/commit?value=1")
        assert conflict.status_code == 409
        assert conflict.json() == {"detail": "Повтор значения"}
        assert (await client.post("/commit?value=3")).status_code == 200
        with pytest.raises(IntegrityError) as error:
            await client.post("/commit?value=1&known=false")
        assert error.value.orig.sqlstate == "23505"
        assert error.value.orig.__cause__.constraint_name == "uq_probe"

    async with AsyncClient(
        transport=ASGITransport(app=probe_app, raise_app_exceptions=False),
        base_url="http://test",
    ) as client:
        failure = await client.post("/commit?value=1&known=false")
        assert failure.status_code == 500
        assert "Traceback" not in failure.text
        assert "uq_probe" not in failure.text
    assert prepared == [2, 1, 3, 1, 1]


@pytest.mark.parametrize(
    ("code", "constraint"),
    [("23505", "uq_other"), ("23503", "uq_probe"), ("23505", None), (None, None)],
)
async def test_unexpected_integrity_error_propagates(
    probe_app: FastAPI, code: str | None, constraint: str | None
) -> None:
    original = Exception()
    if code:
        original.sqlstate = code
    if constraint:
        original.__cause__ = Exception()
        original.__cause__.constraint_name = constraint
    error = IntegrityError(None, None, original)

    @probe_app.get("/error")
    async def fail(request: Request):
        request.state.unique_conflicts = {"uq_probe": "Повтор значения"}
        raise error

    async with AsyncClient(
        transport=ASGITransport(app=probe_app), base_url="http://test"
    ) as client:
        with pytest.raises(IntegrityError) as caught:
            await client.get("/error")
        assert caught.value is error


async def wait_for_lock(
    observer: AsyncSession, writer_pid: int, waiter_pid: int, task: asyncio.Task
) -> None:
    while writer_pid not in await observer.scalar(
        text("SELECT pg_blocking_pids(:pid)"), {"pid": waiter_pid}
    ):
        assert not task.done(), "Запрос не дождался блокировки строки"


async def test_lock_refreshes_stale_user(
    independent_sessions: Sessions, inserted_ids: list[int]
) -> None:
    async with independent_sessions.begin() as setup:
        user = User(
            name="До изменения", login=uuid4().hex, role="developer", is_active=False
        )
        await UserRepository(setup).add(user)
        inserted_ids.append(user.id)

    async with (
        asyncio.timeout(10),
        independent_sessions() as writer,
        independent_sessions() as waiter,
        independent_sessions() as observer,
    ):
        writer_pid = await backend_pid(writer)
        waiter_pid = await backend_pid(waiter)
        assert len({writer_pid, waiter_pid, await backend_pid(observer)}) == 3

        stale = await waiter.get(User, user.id)
        assert stale.name == "До изменения"
        current = await UserRepository(writer).get_for_update(user.id)
        current.name = "После изменения"
        await writer.flush()

        async with asyncio.TaskGroup() as group:
            locked = group.create_task(UserRepository(waiter).get_for_update(user.id))
            await wait_for_lock(observer, writer_pid, waiter_pid, locked)
            await writer.commit()

        assert locked.result() is stale
        assert stale.name == "После изменения"
        stale.name += "!"
        await waiter.commit()
        assert (await observer.get(User, user.id)).name == "После изменения!"


async def test_concurrent_head_creation(
    independent_sessions: Sessions, inserted_ids: list[int]
):
    from sqlalchemy.exc import IntegrityError

    from app.db.session import unique_constraint
    from app.users.schemas import NewAccount
    from app.users.service import create_head

    barrier = asyncio.Barrier(2)
    pids = set()
    logins = [uuid4().hex, uuid4().hex]

    async def create(login: str):
        try:
            async with independent_sessions.begin() as s:
                pids.add(await backend_pid(s))
                await barrier.wait()
                users = UserRepository(s)
                await create_head(
                    users, NewAccount(name="Глава", login=login, password=uuid4().hex)
                )
                inserted_ids.append((await users.by_login(login)).id)
            return "created"
        except IntegrityError as exc:
            return unique_constraint(exc)

    async with asyncio.timeout(15):
        outcomes = await asyncio.gather(*(create(login) for login in logins))
    assert len(pids) == 2
    assert sorted(outcomes) == ["created", "uq_users_one_head"]
    async with independent_sessions() as check:
        assert (
            await check.scalars(select(User.id).where(User.role == "head"))
        ).all() == inserted_ids


async def test_disable_rollback_preserves_sessions(
    independent_sessions: Sessions, inserted_ids: list[int]
):
    from datetime import UTC, datetime, timedelta

    from app.users.models import UserSession
    from app.users.service import authenticate, disable_employee, token_digest

    tokens = [uuid4().hex for _ in range(3)]
    async with independent_sessions.begin() as s:
        users = UserRepository(s)
        for role in ("developer", "head"):
            account = User(
                name=role,
                login=uuid4().hex,
                role=role,
                is_active=True,
                password_hash="unused",
            )
            await users.add(account)
            inserted_ids.append(account.id)
        target, head = inserted_ids
        for token, user_id in zip(tokens, (head, target, target), strict=True):
            await users.add_session(
                UserSession(
                    token_hash=token_digest(token),
                    user_id=user_id,
                    expires_at=datetime.now(UTC) + timedelta(hours=1),
                )
            )
    try:
        async with independent_sessions() as observer:
            observer_pid = await backend_pid(observer)
            with pytest.raises(RuntimeError, match="Сбой команды"):
                async with independent_sessions.begin() as s:
                    assert await backend_pid(s) != observer_pid
                    users = UserRepository(s)
                    actor = await authenticate(users, tokens[0])
                    await disable_employee(users, actor, target)
                    assert not (await s.get(User, target)).is_active
                    assert (
                        await s.scalar(
                            select(UserSession).where(UserSession.user_id == target)
                        )
                        is None
                    )
                    raise RuntimeError("Сбой команды")
            assert (await observer.get(User, target)).is_active
            digests = await observer.scalars(
                select(UserSession.token_hash).where(UserSession.user_id == target)
            )
            assert set(digests) == {token_digest(t) for t in tokens[1:]}
    finally:
        async with independent_sessions.begin() as s:
            await s.execute(
                delete(UserSession).where(UserSession.user_id.in_(inserted_ids))
            )


async def test_cli_repeat_keeps_first_password(
    independent_sessions: Sessions, inserted_ids: list[int], monkeypatch
):
    from argon2 import PasswordHasher

    from app.users import cli
    from app.users.schemas import NewAccount

    monkeypatch.setattr(cli, "session_factory", independent_sessions)
    login = uuid4().hex
    initial = NewAccount(name="Глава", login=login.upper(), password=uuid4().hex)
    assert await cli.initialize(initial)
    async with independent_sessions() as check:
        head = await UserRepository(check).by_login(login)
        inserted_ids.append(head.id)
        original_hash = head.password_hash
        assert PasswordHasher().verify(
            original_hash, initial.password.get_secret_value()
        )
    assert not await cli.initialize(
        NewAccount(name="Другой", login=login, password=uuid4().hex)
    )
    async with independent_sessions() as check:
        current = await UserRepository(check).by_login(login)
        assert current.id == head.id and current.name == initial.name
        assert current.password_hash == original_hash


@pytest.fixture
async def project_owner(independent_sessions: Sessions, inserted_ids: list[int]):
    from datetime import UTC, datetime, timedelta

    from app.projects.models import Project
    from app.reviews.models import ReviewCycle
    from app.revisions.models import Revision
    from app.users.models import UserSession
    from app.users.service import Actor, token_digest

    digest = token_digest(uuid4().hex)
    async with independent_sessions.begin() as s:
        users = UserRepository(s)
        owner = User(
            name="Владелец",
            login=uuid4().hex,
            role="manager",
            is_active=True,
            password_hash="unused",
        )
        await users.add(owner)
        inserted_ids.append(owner.id)
        await users.add_session(
            UserSession(
                token_hash=digest,
                user_id=owner.id,
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
        )
    try:
        yield Actor(Employee.model_validate(owner), digest)
    finally:
        async with independent_sessions.begin() as s:
            ids = select(Project.id).where(Project.owner_id == owner.id)
            await s.execute(delete(ReviewCycle).where(ReviewCycle.project_id.in_(ids)))
            await s.execute(delete(Revision).where(Revision.project_id.in_(ids)))
            await s.execute(delete(Project).where(Project.owner_id == owner.id))
            await s.execute(delete(UserSession).where(UserSession.token_hash == digest))


async def test_cycle_failure_rolls_back_project_and_revision(
    independent_sessions: Sessions, project_owner
):
    from datetime import UTC, datetime

    from app.projects.models import Project
    from app.projects.repository import ProjectRepository
    from app.projects.schemas import CreateProject
    from app.projects.service import create_project
    from app.reviews.models import ReviewCycle
    from app.reviews.repository import ReviewRepository
    from app.revisions.models import Revision
    from app.revisions.repository import RevisionRepository

    ids = []

    def invalidate_cycle(mapper, connection, cycle):
        ids.extend((cycle.project_id, cycle.revision_id))
        cycle.state = "invalid"
        cycle.number = 1
        cycle.started_at = cycle.finished_at = datetime.now(UTC)

    async with independent_sessions() as observer:
        observer_pid = await backend_pid(observer)
        event.listen(ReviewCycle, "before_insert", invalidate_cycle)
        try:
            with pytest.raises(IntegrityError) as failure:
                async with independent_sessions.begin() as s:
                    assert observer_pid != await backend_pid(s)
                    await create_project(
                        UserRepository(s),
                        ProjectRepository(s),
                        RevisionRepository(s),
                        ReviewRepository(s),
                        project_owner,
                        CreateProject(form_id=uuid4()),
                    )
        finally:
            event.remove(ReviewCycle, "before_insert", invalidate_cycle)
        assert failure.value.orig.sqlstate == "23514"
        assert failure.value.orig.__cause__.constraint_name == "ck_review_cycles_state"
        assert len(ids) == 2 and all(ids)
        assert await observer.get(Project, ids[0]) is None
        assert await observer.get(Revision, ids[1]) is None
        assert (
            await observer.scalar(
                select(ReviewCycle).where(ReviewCycle.project_id == ids[0])
            )
            is None
        )


async def test_lock_refreshes_project_and_rejects_stale_save(
    independent_sessions: Sessions, project_owner
):
    from app.projects.models import Project
    from app.projects.repository import ProjectRepository
    from app.projects.schemas import CreateProject, EditDraft
    from app.projects.service import ProjectConflict, create_project, edit_draft
    from app.reviews.models import ReviewCycle
    from app.reviews.repository import ReviewRepository
    from app.revisions.repository import RevisionRepository

    async with independent_sessions.begin() as s:
        pid = await create_project(
            UserRepository(s),
            ProjectRepository(s),
            RevisionRepository(s),
            ReviewRepository(s),
            project_owner,
            CreateProject(form_id=uuid4()),
        )
        cid = await s.scalar(
            select(ReviewCycle.id).where(ReviewCycle.project_id == pid)
        )
    async with (
        asyncio.timeout(10),
        independent_sessions() as writer,
        independent_sessions() as waiter,
        independent_sessions() as observer,
    ):
        wpid = await backend_pid(writer)
        qpid = await backend_pid(waiter)
        assert len({wpid, qpid, await backend_pid(observer)}) == 3
        stale = await waiter.get(Project, pid)
        assert stale.draft_version == 1
        form = dict(draft_cycle_id=cid, draft_version=1)
        await edit_draft(
            UserRepository(writer),
            ProjectRepository(writer),
            project_owner,
            pid,
            EditDraft(**form, name="Первый"),
        )
        await writer.flush()
        # Чужая карточка отсекается до захвата блокировки.
        assert (
            await ProjectRepository(observer).lock(pid, project_owner.user.id + 1)
            is None
        )

        async def submit():
            with pytest.raises(ProjectConflict) as exc:
                await edit_draft(
                    UserRepository(waiter),
                    ProjectRepository(waiter),
                    project_owner,
                    pid,
                    EditDraft(**form, name="Второй"),
                )
            return exc.value.card

        async with asyncio.TaskGroup() as group:
            task = group.create_task(submit())
            await wait_for_lock(observer, wpid, qpid, task)
            await writer.commit()
        assert task.result().draft_version == stale.draft_version == 2
        assert task.result().name == stale.name == "Первый"
        await waiter.rollback()
        result = await observer.get(Project, pid)
        assert (result.name, result.draft_version) == ("Первый", 2)
