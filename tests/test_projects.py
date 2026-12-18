from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.projects.models import Project
from app.reviews.models import ReviewCycle
from app.revisions.models import Revision
from tests.helpers import create, draft_data, hidden

type Sessions = async_sessionmaker[AsyncSession]


async def counts(factory: Sessions) -> list[int]:
    async with factory() as s:
        return [
            await s.scalar(select(func.count()).select_from(t))
            for t in (Project, Revision, ReviewCycle)
        ]


async def test_empty_project_and_partial_save(
    client: AsyncClient, team, test_session_factory: Sessions
):
    url = await create(client)
    assert await counts(test_session_factory) == [1, 1, 1]
    async with test_session_factory() as s:
        p = (await s.scalars(select(Project))).one()
        revision = (await s.scalars(select(Revision))).one()
        cycle = (await s.scalars(select(ReviewCycle))).one()
        assert p.owner_id == -1 and p.draft_version == 1
        assert p.name is p.customer_name is None
        assert (
            cycle.project_id == p.id == revision.project_id
            and cycle.revision_id == revision.id
        )
        assert (
            revision.number
            is revision.fixed_at
            is cycle.number
            is cycle.started_at
            is None
        )
        assert cycle.state == "draft" and cycle.finished_at is None
    for changes in (
        dict(name="  <тест>  ", customer_name="  "),
        dict(customer_name=" Компания "),
    ):
        data = draft_data(await client.get(url))
        assert (
            await client.post(url + "/draft", data=data | changes)
        ).status_code == 303
    page = await client.get(url)
    assert "&lt;тест&gt;" in page.text and "<тест>" not in page.text
    assert hidden(page)["draft_version"] == "3"
    async with test_session_factory() as s:
        current = await s.get(Project, p.id)
        assert (current.name, current.customer_name) == ("<тест>", "Компания")


async def test_form_replay_is_scoped_to_owner(
    client: AsyncClient, team, test_session_factory: Sessions
):
    data = hidden(await client.get("/projects"))
    assert UUID(data["form_id"]).version == 4
    first = await create(client, form_id=data["form_id"], name="Первый")
    replay = await client.post("/projects", data=data | dict(name="Второй"))
    assert replay.status_code == 409 and first in replay.text
    assert "Первый" in replay.text and "Второй" not in replay.text
    assert await counts(test_session_factory) == [1, 1, 1]
    assert await create(client, name="Первый") != first
    client.cookies.set("session", team["other"])
    assert await create(client, form_id=data["form_id"]) != first
    assert await counts(test_session_factory) == [3, 3, 3]


async def test_project_visibility_and_forged_fields(
    client: AsyncClient, team, test_session_factory: Sessions
):
    url = await create(client, name="Чужой проект")
    data = draft_data(await client.get(url))
    forged = data | dict(owner_id="-2", name="Замена")
    assert (await client.post(url + "/draft", data=forged)).status_code == 422
    form = hidden(await client.get("/projects"))
    assert (
        await client.post("/projects", data=form | dict(owner_id="-2"))
    ).status_code == 422
    for path, fields in (("/projects", form), (url + "/draft", data)):
        assert (
            await client.post(path, data=fields | dict(csrf="нет"))
        ).status_code == 403
    for login in ("other", "developer", "head"):
        client.cookies.set("session", team[login])
        index = await client.get("/projects")
        page = await client.get(url)
        token = hidden(await client.get("/", follow_redirects=True))["csrf"]
        attempted = await client.post(
            url + "/draft", data=data | dict(name="Замена", csrf=token)
        )
        if login == "head":
            assert index.status_code == page.status_code == 200
            assert "Чужой проект" in index.text and "Чужой проект" in page.text
            assert "draft_version" not in hidden(page) and attempted.status_code == 403
        else:
            assert index.status_code == (200 if login == "other" else 403)
            assert "Чужой проект" not in index.text
            assert page.status_code == attempted.status_code == 404
            assert "Чужой проект" not in page.text + attempted.text
        if login != "other":
            assert (
                await client.post("/projects", data=form | dict(csrf=token))
            ).status_code == 403
    assert await counts(test_session_factory) == [1, 1, 1]
    async with test_session_factory() as s:
        p = (await s.scalars(select(Project))).one()
        assert (p.name, p.draft_version, p.owner_id) == ("Чужой проект", 1, -1)


async def test_tabs_and_mismatched_cycle(
    client: AsyncClient, team, test_session_factory: Sessions
):
    url = await create(client)
    other = await create(client, name="Другой проект")
    other_form = draft_data(await client.get(other))
    old = draft_data(await client.get(url))
    for i in range(3):
        data = draft_data(await client.get(url))
        assert (
            await client.post(url + "/draft", data=data | dict(name=str(i)))
        ).status_code == 303
    data = draft_data(await client.get(url))
    assert data["draft_version"] == "4"
    mixed = data | dict(draft_cycle_id=other_form["draft_cycle_id"], name="Подмена")
    assert (await client.post(url + "/draft", data=mixed)).status_code == 409
    assert (
        await client.post(url + "/draft", data=data | dict(name="Актуально"))
    ).status_code == 303
    stale = await client.post(url + "/draft", data=data | dict(name="Прежние правки"))
    assert stale.status_code == 409 and "Прежние правки" in stale.text
    assert 'value="Актуально"' in stale.text and hidden(stale)["draft_version"] == "5"
    assert url in stale.text
    for missing in ("draft_version", "draft_cycle_id"):
        bad = old.copy()
        del bad[missing]
        assert (await client.post(url + "/draft", data=bad)).status_code == 422
    fresh = await client.get(url)
    assert "Прежние правки" not in fresh.text
    assert hidden(fresh)["draft_version"] == "5"
    assert draft_data(await client.get(other)) == other_form
    assert await counts(test_session_factory) == [2, 2, 2]


async def test_details_frozen_after_launch_even_on_rework(
    client: AsyncClient, team, test_session_factory: Sessions
):
    url = await create(client, name="Зафиксировано")
    now = datetime.now(UTC)
    async with test_session_factory.begin() as s:
        c = (await s.scalars(select(ReviewCycle))).one()
        r = await s.get(Revision, c.revision_id)
        c.number = r.number = 1
        c.started_at = c.finished_at = r.fixed_at = now
        c.state = "returned_by_developer"
        await s.flush()
        new = Revision(project_id=c.project_id)
        s.add(new)
        await s.flush()
        draft = ReviewCycle(project_id=c.project_id, revision_id=new.id, state="draft")
        s.add(draft)
        await s.flush()
        new_id = draft.id
    page = await client.get(url)
    assert "Доработка" in page.text and 'name="name"' not in page.text
    assert 'name="customer_name"' not in page.text
    assert hidden(page)["draft_cycle_id"] == str(new_id)
    response = await client.post(
        url + "/draft",
        data=dict(
            csrf=hidden(page)["csrf"],
            draft_cycle_id=new_id,
            draft_version=1,
            name="Замена",
        ),
    )
    assert response.status_code == 409
    async with test_session_factory() as s:
        p = (await s.scalars(select(Project))).one()
        assert p.name == "Зафиксировано" and p.draft_version == 1


async def test_database_guards(
    client: AsyncClient, team, test_session_factory: Sessions
):
    from sqlalchemy.exc import IntegrityError

    await create(client)
    await create(client)
    async with test_session_factory.begin() as s:
        p, q = (await s.scalars(select(Project).order_by(Project.id))).all()
        r, other = (await s.scalars(select(Revision).order_by(Revision.id))).all()
        cycle = await s.scalar(
            select(ReviewCycle).where(ReviewCycle.project_id == p.id)
        )
        now = datetime.now(UTC)
        assert p.draft_version == 1
        approved = dict(
            project_id=p.id,
            revision_id=r.id,
            state="approved",
            actor_id=-3,
            number=1,
            started_at=now,
            submitted_at=now,
            finished_at=now,
        )
        # Сначала устраняем конкуренцию с ограничением единственного открытого цикла.
        for obj, code, constraint in [
            (
                ReviewCycle(**(approved | dict(revision_id=other.id))),
                "23503",
                "fk_review_cycles_project_id_revision_id_revisions",
            ),
            (
                ReviewCycle(project_id=p.id, revision_id=r.id, state="draft"),
                "23505",
                "uq_review_cycles_open",
            ),
            (Revision(project_id=p.id), "23505", "uq_revisions_project_id_number"),
            (Revision(project_id=p.id, number=1), "23514", "ck_revisions_fixed"),
            (
                Project(owner_id=-1, form_id=p.form_id),
                "23505",
                "uq_projects_owner_id_form_id",
            ),
            (
                Project(owner_id=-1, form_id=uuid4(), draft_version=0),
                "23514",
                "ck_projects_version",
            ),
            (
                Project(owner_id=-1, form_id=uuid4(), closed_at=now),
                "23514",
                "ck_projects_closure",
            ),
            (
                ReviewCycle(**(approved | dict(actor_id=None))),
                "23514",
                "ck_review_cycles_actor",
            ),
            (
                ReviewCycle(**(approved | dict(submitted_at=None))),
                "23514",
                "ck_review_cycles_submission",
            ),
            (
                ReviewCycle(**(approved | dict(number=None))),
                "23514",
                "ck_review_cycles_start",
            ),
            (
                ReviewCycle(**(approved | dict(finished_at=None))),
                "23514",
                "ck_review_cycles_finish",
            ),
        ]:
            with pytest.raises(IntegrityError) as err:
                async with s.begin_nested():
                    s.add(obj)
            assert (
                err.value.orig.sqlstate,
                err.value.orig.__cause__.constraint_name,
            ) == (code, constraint)
        assert q.id == other.project_id
        cycle.state = "approved"
        cycle.number = r.number = 1
        cycle.started_at = cycle.submitted_at = cycle.finished_at = r.fixed_at = now
        cycle.actor_id = -3
        await s.flush()
        with pytest.raises(IntegrityError) as err:
            async with s.begin_nested():
                s.add(ReviewCycle(**(approved | dict(number=2))))
        assert err.value.orig.sqlstate == "23505"
        assert err.value.orig.__cause__.constraint_name == "uq_review_cycles_approved"
