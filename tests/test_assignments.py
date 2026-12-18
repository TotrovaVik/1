from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.projects.models import Project
from app.reviews.models import ReviewCycle, ReviewTask, TaskFile
from app.revisions.models import Revision
from app.users.models import User
from tests.helpers import (
    assign,
    create,
    documents,
    download_url,
    draft_data,
    hidden,
    pdf,
    ready,
    start,
    task_ids,
    upload,
)


async def test_minimal_launch_and_access(client, team, test_session_factory):
    url, [task] = await ready(client, launch=False)
    draft = await client.get(url)
    [pair] = documents(draft)
    path = download_url(*pair)
    data = draft_data(draft)
    assert (await client.get("/tasks")).status_code == 403
    async with test_session_factory() as s:
        row = await s.get(ReviewTask, task)
        cycle = await s.get(ReviewCycle, row.cycle_id)
        revision = await s.get(Revision, cycle.revision_id)
        assert (
            row.due_at
            is cycle.number
            is cycle.started_at
            is revision.number
            is revision.fixed_at
            is None
        )
    client.cookies.set("session", team["developer"])
    assert "Проверка условий" not in (await client.get("/tasks")).text
    for link in (path, url, f"/tasks/{task}"):
        assert (await client.get(link)).status_code == 404
    client.cookies.set("session", team["manager"])
    assert (await start(client, url, data)).status_code == 303
    assert (await start(client, url, data)).status_code == 409
    assert (
        await assign(client, url, task=task, data=data, instruction="нет")
    ).status_code == 409
    assert (
        await client.post(url + "/draft", data=data | dict(customer_name="нет"))
    ).status_code == 409
    assert (await upload(client, url, data=data, kind="other")).status_code == 409
    page = await client.get(url)
    assert (
        "Техническая проверка" in page.text and "Получено 0 ответов из 1" in page.text
    )
    assert "draft_version" not in hidden(page)
    async with test_session_factory() as s:
        row = (await s.scalars(select(ReviewTask))).one()
        cycle = (await s.scalars(select(ReviewCycle))).one()
        revision = (await s.scalars(select(Revision))).one()
        assert (row.id, row.instruction, row.cycle_id) == (
            task,
            "Поручение -4",
            cycle.id,
        )
        assert cycle.number == revision.number == 1
        assert cycle.started_at == revision.fixed_at and cycle.started_at
        assert cycle.state == "technical" and cycle.submitted_at is None
    client.cookies.set("session", team["developer"])
    assert f"/tasks/{task}" in (await client.get("/tasks")).text
    detail = await client.get(f"/tasks/{task}")
    assert "Поручение -4" in detail.text and "весь комплект" in detail.text
    assert path in detail.text and (await client.get(path)).status_code == 200
    assert (await client.get(url)).status_code == 404
    client.cookies.set("session", team["second"])
    assert (await client.get(f"/tasks/{task}")).status_code == 404
    assert (await client.get(path)).status_code == 404


async def test_missing_fields_and_inactive_people(client, team, test_session_factory):
    url = await create(client, name="   ", customer_name="\n")
    for dev in (-1, -3, 9999):
        assert (await assign(client, url, dev)).status_code == 422
    for kind in ("missing", "contract", "developer", "whitespace"):
        if kind == "contract":
            assert (await upload(client, url)).status_code == 303
        if kind == "developer":
            assert (await assign(client, url, instruction="\r\n")).status_code == 303
        if kind == "whitespace":
            [t] = task_ids(await client.get(url))
            assert (
                await assign(client, url, task=t, instruction="п.3.2\r\nп.4.2")
            ).status_code == 303
        err = await start(client, url)
        assert err.status_code == 422 and "заказчика" in err.text
        if kind == "missing":
            assert "договор" in err.text
        if kind == "contract":
            assert "разработчика" in err.text
        if kind == "developer":
            assert "инструкцию" in err.text
    data = draft_data(await client.get(url))
    assert (
        await client.post(
            url + "/draft", data=data | dict(name="Проект", customer_name="ООО")
        )
    ).status_code == 303
    assert (await assign(client, url)).status_code == 409
    async with test_session_factory.begin() as s:
        (await s.get(User, -4)).is_active = False
    assert (await assign(client, url, task=t)).status_code == 422
    assert (await start(client, url)).status_code == 422
    async with test_session_factory() as s:
        cycle = await s.scalar(select(ReviewCycle))
        revision = await s.scalar(select(Revision))
        assert (
            cycle.started_at
            is cycle.number
            is revision.fixed_at
            is revision.number
            is None
        )
        row = (await s.scalars(select(ReviewTask))).one()
        assert row.instruction == "п.3.2\nп.4.2"
    assert (await assign(client, url, -5, task=t)).status_code == 303
    assert (await start(client, url)).status_code == 303
    async with test_session_factory() as s:
        assert await s.scalar(select(ReviewCycle.number)) == 1
        assert await s.scalar(select(Revision.number)) == 1


async def test_stale_selection_per_assignment(client, team, test_session_factory):
    url = await create(client, name="Карта", customer_name="Клиент")
    for kind, name in [
        ("contract", "Договор.pdf"),
        ("spec", "ТЗ.pdf"),
        ("sla", "SLA.pdf"),
    ]:
        assert (await upload(client, url, kind, name)).status_code == 303
    old = documents(await client.get(url))[1]
    for dev in (-4, -5):
        assert (
            await assign(
                client,
                url,
                dev,
                instruction="Прочитать",
                selection="selected",
                file_ids=[old[1]],
            )
        ).status_code == 303
    first, second = task_ids(await client.get(url))
    data = draft_data(await client.get(url))
    assert (
        await client.post(f"{url}/draft/files/{old[1]}/remove", data=data)
    ).status_code == 303
    assert (await upload(client, url, "spec", "ТЗ.pdf")).status_code == 303
    page = await client.get(url)
    new = documents(page)[-1]
    assert new != old and page.text.count("В комплекте больше нет") == 2
    assert (await client.get(download_url(*old))).status_code == 404
    assert (
        await assign(client, url, task=first, instruction="Изменили только текст")
    ).status_code == 303
    error = await start(client, url)
    assert error.status_code == 422 and all(
        f"№ {i}." in error.text for i in [first, second]
    )
    assert (
        await assign(client, url, task=first, selection="selected", file_ids=[new[1]])
    ).status_code == 303
    error = await start(client, url)
    assert (
        error.status_code == 422
        and f"№ {second}." in error.text
        and f"№ {first}." not in error.text
    )
    async with test_session_factory() as s:
        assert await s.get(TaskFile, (second, old[1])) is not None
    assert (
        await assign(client, url, -5, task=second, selection="all")
    ).status_code == 303
    assert (await start(client, url)).status_code == 303
    for dev, task, count in [("developer", first, 1), ("second", second, 0)]:
        client.cookies.set("session", team[dev])
        detail = await client.get(f"/tasks/{task}")
        assert "В комплекте больше нет" not in detail.text
        files = documents(detail)
        assert len(files) == 3 and new in files and old not in files
        assert detail.text.count("К проверке") == count
        for pair in files:
            assert (await client.get(download_url(*pair))).status_code == 200
        assert (await client.get(download_url(*old))).status_code == 404


async def test_guard_all_changes_and_mixed_ids(client, team, test_session_factory):
    url, [task] = await ready(client, launch=False)
    other, [other_task] = await ready(client, launch=False)
    old = draft_data(await client.get(other))
    pair = documents(await client.get(other))[0]
    form = draft_data(await client.get(url))
    assert (
        await assign(client, url, task=other_task, instruction="подмена")
    ).status_code == 404
    assert (
        await client.post(f"{url}/draft/tasks/{other_task}/remove", data=form)
    ).status_code == 404
    assert (await start(client, url, old)).status_code == 409
    assert (await assign(client, url, task=task, data=old)).status_code == 409
    assert (await start(client, url, form | {"state": "technical"})).status_code == 422
    for changes in (
        dict(selection="selected", file_ids=[pair[1]]),
        dict(selection="selected"),
        dict(selection="all", file_ids=[pair[1]]),
        dict(file_ids=[pair[1]]),
    ):
        assert (await assign(client, url, task=task, **changes)).status_code == 422
    assert form == draft_data(await client.get(url))
    doc = documents(await client.get(url))[0]
    for changes in (
        dict(instruction="Первая правка"),
        dict(due_at="2026-03-20T14:00"),
        dict(selection="selected", file_ids=[doc[1]]),
        dict(selection="all"),
        dict(due_at=""),
    ):
        assert (await assign(client, url, task=task, **changes)).status_code == 303
        assert (await start(client, url, form)).status_code == 409
        conflict = await assign(
            client, url, task=task, data=form, instruction="устаревшее"
        )
        assert conflict.status_code == 409 and "Первая правка" in conflict.text
        assert f"/revisions/{doc[0]}/files/{doc[1]}" in conflict.text
        fresh = draft_data(await client.get(url))
        assert int(fresh["draft_version"]) == int(form["draft_version"]) + 1
        form = fresh
    async with test_session_factory() as s:
        assert (await s.get(ReviewTask, task)).due_at is None
        assert (await s.get(ReviewTask, other_task)).instruction == "Поручение -4"
    assert (
        await client.post(f"{url}/draft/tasks/{task}/remove", data=form)
    ).status_code == 303
    assert (await start(client, url, form)).status_code == 409
    assert (
        task_ids(await client.get(url)) == []
        and draft_data(await client.get(other)) == old
    )
    client.cookies.set("session", team["other"])
    token = hidden(await client.get("/projects"))["csrf"]
    assert (
        await assign(client, url, task=other_task, data=old | dict(csrf=token))
    ).status_code == 404
    assert (await start(client, url, old | dict(csrf=token))).status_code == 404


@pytest.mark.parametrize("field", ["name", "customer_name"])
async def test_launch_checks_visible_details(client, team, test_session_factory, field):
    url, _ = await ready(client, launch=False)
    page = await client.get(url)
    form = page.text.split('<form id="project-draft"', 1)[1].split("</form>", 1)[0]
    assert f'name="{field}"' in form
    assert f'form="project-draft" formaction="{url}/draft/start"' in page.text
    data = draft_data(page)
    details = dict(name="Проверка условий", customer_name="Клиент")
    edited = details | {field: "Новые данные"}
    # Обычный POST той же формы при отключённом JavaScript.
    conflict = await start(client, url, data | edited)
    assert conflict.status_code == 409 and "Новые данные" in conflict.text
    assert "Сохраните" in conflict.text
    assert draft_data(await client.get(url)) == data
    async with test_session_factory() as s:
        assert (await s.scalar(select(ReviewCycle))).state == "draft"
        assert (await s.scalar(select(Revision))).fixed_at is None
        assert getattr(await s.scalar(select(Project)), field) == details[field]
    assert (await client.post(url + "/draft", data=data | edited)).status_code == 303
    assert (await start(client, url, data | edited)).status_code == 409
    stale = await start(client, url, data)
    assert stale.status_code == 409 and "Ваши несохранённые данные" not in stale.text
    saved = draft_data(await client.get(url))
    assert (await start(client, url, saved | edited)).status_code == 303
    card = await client.get(url)
    assert "Техническая проверка" in card.text and "Новые данные" in card.text
    assert 'name="customer_name"' not in card.text


@pytest.mark.parametrize("missing", [True, False])
async def test_start_requires_bytes(client, team, store, test_session_factory, missing):
    url, _ = await ready(client, launch=False)
    [item] = store.iterdir()
    content = item.read_bytes()
    if missing:
        item.unlink()
    else:
        changed = pdf("next")
        assert len(changed) == len(content) and changed != content
        item.write_bytes(changed)
    response = await start(client, url)
    assert response.status_code == 503 and str(store) not in response.text
    async with test_session_factory() as s:
        assert (await s.scalar(select(ReviewCycle))).state == "draft"
        assert (await s.scalar(select(Revision))).fixed_at is None
        assert await s.scalar(select(Project.draft_version)) == 3
    item.write_bytes(content)
    assert (await start(client, url)).status_code == 303


async def test_deadlines_and_multiple_files(client, team, test_session_factory):
    from app.projects.repository import ProjectRepository
    from app.reviews.schemas import AssignmentView

    url, [task] = await ready(client, launch=False)
    assert (await upload(client, url, "warranty", "Приложение.pdf")).status_code == 303
    a, b = documents(await client.get(url))
    for value in (
        "2026-11-18",
        "2026-11-18T13:00Z",
        "2026-11-18T13:00-03:00",
        "2026-99-99T12:00",
        "0001-01-01T01:00",
        "12345",
    ):
        assert (await assign(client, url, task=task, due_at=value)).status_code == 422
    assert (
        await assign(
            client, url, task=task, selection="selected", file_ids=[a[1], a[1]]
        )
    ).status_code == 422
    at = datetime(2020, 1, 1, 10, tzinfo=UTC)
    for value in ("2020-01-01T13:00", "2020-01-01T13:00:00+03:00"):
        assert (
            await assign(
                client,
                url,
                task=task,
                due_at=value,
                selection="selected",
                file_ids=[a[1], b[1]],
            )
        ).status_code == 303
        async with test_session_factory() as s:
            card = (
                await ProjectRepository(s).cards(
                    owner_id=-1, project_id=int(url.split("/")[-1])
                )
            )[0]
            current: AssignmentView = card.tasks[0]
            assert current.due_at == at and set(current.file_ids) == {a[1], b[1]}
            assert not current.overdue(at) and current.overdue(
                at + timedelta(microseconds=1)
            )
    assert (await start(client, url)).status_code == 303
    client.cookies.set("session", team["developer"])
    page = await client.get(f"/tasks/{task}")
    assert "01.01.2020 13:00" in page.text and "Просрочено" in page.text


async def test_previous_cycle_id_with_identical_files(
    client, team, test_session_factory
):
    from app.revisions.models import RevisionFile

    url, [old_task] = await ready(client, launch=False)
    before = await client.get(url)
    data = draft_data(before)
    assert (await start(client, url, data)).status_code == 303
    async with test_session_factory.begin() as s:
        project = await s.scalar(select(Project))
        cycle = await s.scalar(select(ReviewCycle))
        cycle.state = "withdrawn"
        cycle.finished_at = cycle.started_at
        cycle.actor_id = -1
        cycle.resolution = "Уточнение"
        project.draft_version += 1
        draft = Revision(project_id=project.id)
        s.add(draft)
        await s.flush()
        s.add(
            RevisionFile(
                revision_id=draft.id,
                file_id=documents(before)[0][1],
                document_kind="contract",
            )
        )
        next_cycle = ReviewCycle(
            project_id=project.id, revision_id=draft.id, state="draft"
        )
        s.add(next_cycle)
        await s.flush()
        s.add(ReviewTask(cycle_id=next_cycle.id, developer_id=-4, instruction="Снова"))
    new = await client.get(url)
    [new_task] = task_ids(new)
    assert old_task != new_task
    forged = draft_data(new) | dict(draft_cycle_id=data["draft_cycle_id"])
    assert (await start(client, url, forged)).status_code == 409
    assert (await assign(client, url, task=old_task)).status_code == 404
    assert (await start(client, url)).status_code == 303
    async with test_session_factory() as s:
        assert (
            await s.get(ReviewCycle, next_cycle.id)
        ).revision_id == cycle.revision_id
        assert await s.get(Revision, draft.id) is None
        assert (await s.get(ReviewTask, new_task)).decision is None


async def test_task_constraints(client, team, test_session_factory):
    url, [task] = await ready(client)
    now = datetime.now(UTC)
    async with test_session_factory.begin() as s:
        row = await s.get(ReviewTask, task)
        fields = dict(cycle_id=row.cycle_id, developer_id=-5)
        for obj, code, constraint in [
            (
                ReviewTask(**(fields | dict(developer_id=-4))),
                "23505",
                "uq_review_tasks_cycle_id_developer_id",
            ),
            (
                ReviewTask(**fields, decision="return", answered_at=now),
                "23514",
                "ck_review_tasks_decision",
            ),
            (
                ReviewTask(**fields, decision="agree"),
                "23514",
                "ck_review_tasks_decision",
            ),
            (
                ReviewTask(**fields, answer_text="x"),
                "23514",
                "ck_review_tasks_decision",
            ),
            (
                ReviewTask(
                    **fields,
                    decision="agree",
                    answered_at=now,
                    revoked_at=now + timedelta(seconds=1),
                ),
                "23514",
                "ck_review_tasks_late",
            ),
            (
                TaskFile(task_id=task, file_id=-1),
                "23503",
                "fk_task_files_file_id_files",
            ),
        ]:
            with pytest.raises(IntegrityError) as err:
                async with s.begin_nested():
                    s.add(obj)
            assert (
                err.value.orig.sqlstate,
                err.value.orig.__cause__.constraint_name,
            ) == (code, constraint)
        row.decision = "return"
        row.answer_text = "Причина"
        row.answered_at = now
        await s.flush()
        second = ReviewTask(
            **fields, decision="return", answered_at=now, answer_text="Вторая"
        )
        with pytest.raises(IntegrityError) as err:
            async with s.begin_nested():
                s.add(second)
        assert (
            err.value.orig.sqlstate == "23505"
            and err.value.orig.__cause__.constraint_name
            == "uq_review_tasks_effective_return"
        )
        second.revoked_at = now
        s.add(second)
        await s.flush()
