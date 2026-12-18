import pytest
from sqlalchemy import select

from app.projects.models import Project
from app.reviews.models import ReviewCycle, ReviewTask, TaskFile
from app.revisions.models import Revision, RevisionFile
from tests.helpers import (
    assign,
    close,
    close_data,
    create,
    cycle_action,
    disable,
    documents,
    download_url,
    draft_data,
    hidden,
    note_data,
    pdf,
    ready,
    reply,
    sign_as,
    start,
    task_ids,
    upload,
)


async def rows(factory):
    async with factory() as s:
        project = (await s.scalars(select(Project))).one()
        cycles = (await s.scalars(select(ReviewCycle).order_by(ReviewCycle.id))).all()
        revisions = (await s.scalars(select(Revision).order_by(Revision.id))).all()
        tasks = (await s.scalars(select(ReviewTask).order_by(ReviewTask.id))).all()
        return project, cycles, revisions, tasks


async def test_decide_only_once_at_approval(client, team, test_session_factory):
    url, [t] = await ready(client)
    old = close_data(await client.get(url))
    cycle = old["cycle_id"]
    assert (await client.get("/approvals")).status_code == 403
    assert (
        await cycle_action(client, team, cycle, "decide", decision="approve")
    ).status_code == 409
    assert "Проверка условий" not in (await client.get("/approvals")).text
    assert (await reply(client, team, t, text="Проверено")).status_code == 303
    assert (await close(client, team, url, data=old)).status_code == 409
    assert (
        await cycle_action(
            client, team, cycle, "decide", who="manager", decision="approve"
        )
    ).status_code == 403
    await sign_as(client, team, "head")
    queue = await client.get("/approvals")
    assert (
        url in queue.text and "Проверено" in queue.text and len(documents(queue)) == 1
    )
    assert (
        await cycle_action(
            client, team, cycle, "decide", decision="return", resolution=" "
        )
    ).status_code == 422
    assert (
        await cycle_action(
            client, team, cycle, "decide", decision="approve", resolution="Согласен"
        )
    ).status_code == 303
    assert url not in (await client.get("/approvals")).text
    project, [first], _, _ = await rows(test_session_factory)
    assert (
        first.state == "approved"
        and first.actor_id == -3
        and first.resolution == "Согласен"
    )
    assert first.submitted_at <= first.finished_at and project.closed_at is None
    for action, fields in [
        ("decide", dict(decision="approve")),
        ("decide", dict(decision="return", resolution="Позже")),
        ("repeat", {}),
        ("withdraw", dict(reason="Позже")),
    ]:
        denied = await cycle_action(client, team, cycle, action, **fields)
        assert denied.status_code == 409 and "Утверждено" in denied.text
    assert (await close(client, team, url, data=old)).status_code == 409
    assert (await reply(client, team, t, text="Проверено")).status_code == 303
    project, [after], revisions, tasks = await rows(test_session_factory)
    assert len(tasks) == len(revisions) == 1
    assert (
        after.finished_at == first.finished_at
        and after.resolution == "Согласен"
        and project.closed_at is None
    )


@pytest.mark.parametrize(
    ("damage", "outcome"),
    [
        ("missing", "withdrawn"),
        ("truncated", "returned_by_head"),
        ("changed", "approved"),
    ],
)
async def test_approval_requires_intact_bundle(
    client, team, store, test_session_factory, damage, outcome
):
    url, [task] = await ready(client, launch=False)
    original = pdf("spec")
    assert (await upload(client, url, "spec", "ТЗ.pdf", original)).status_code == 303
    assert (await start(client, url)).status_code == 303
    contract, spec = documents(await client.get(url))
    assert (await reply(client, team, task)).status_code == 303
    _, [before], _, _ = await rows(test_session_factory)
    path = next(p for p in store.iterdir() if p.read_bytes() == original)
    if damage == "missing":
        path.unlink()
    elif damage == "truncated":
        path.write_bytes(original[:-1])
    else:
        other = pdf("next")
        assert len(other) == len(original) and other != original
        path.write_bytes(other)
    await sign_as(client, team, "other")
    assert (await client.get(download_url(*spec))).status_code == 404
    await sign_as(client, team, "head")
    assert (await client.get(download_url(*contract))).content == pdf()
    download = await client.get(download_url(*spec))
    decision = await cycle_action(
        client, team, before.id, "decide", decision="approve", resolution="Проверено"
    )
    for failed in (download, decision):
        assert failed.status_code == 503
        assert str(store) not in failed.text and path.name not in failed.text
        assert "content-disposition" not in failed.headers
    _, [pending], _, [answer] = await rows(test_session_factory)
    assert pending.state == "approval" and pending.submitted_at == before.submitted_at
    assert pending.finished_at is pending.actor_id is pending.resolution is None
    assert answer.decision == "agree"
    if outcome == "approved":
        path.write_bytes(original)
        assert (await client.get(download_url(*spec))).content == original
        result = await cycle_action(
            client, team, before.id, "decide", decision="approve"
        )
    elif outcome == "returned_by_head":
        result = await cycle_action(
            client,
            team,
            before.id,
            "decide",
            decision="return",
            resolution="Проверить ТЗ",
        )
    else:
        result = await cycle_action(
            client, team, before.id, "withdraw", reason="Нет ТЗ"
        )
    assert result.status_code == 303
    _, [finished], _, _ = await rows(test_session_factory)
    assert finished.state == outcome


async def test_repeat_after_head_return_and_stale_forms(
    client, team, test_session_factory
):
    url, [t] = await ready(client, launch=False)
    assert (
        await assign(client, url, task=t, due_at="2026-03-01T10:00")
    ).status_code == 303
    draft = await client.get(url)
    old = draft_data(draft)
    first_id = old["draft_cycle_id"]
    assert (await start(client, url)).status_code == 303
    assert (await reply(client, team, t, text="Решение Ц1")).status_code == 303
    assert (
        await cycle_action(
            client, team, first_id, "decide", decision="return", resolution="Уточнить"
        )
    ).status_code == 303
    assert (await cycle_action(client, team, first_id, "repeat")).status_code == 303
    assert (await cycle_action(client, team, first_id, "repeat")).status_code == 409
    page = await client.get(url)
    new = draft_data(page)
    assert int(new["draft_version"]) == int(old["draft_version"]) + 1
    assert new["draft_cycle_id"] != first_id
    assert (
        await client.post(url + "/draft", data=new | dict(name="другое"))
    ).status_code == 409
    assert (await start(client, url, old)).status_code == 409
    _, cycles, revisions, tasks = await rows(test_session_factory)
    assert len(cycles) == len(revisions) == len(tasks) == 2
    assert cycles[1].number is cycles[1].resolution is cycles[1].actor_id is None
    assert tasks[0].due_at and tasks[1].instruction == tasks[0].instruction
    assert (
        tasks[1].decision
        is tasks[1].answered_at
        is tasks[1].due_at
        is tasks[1].revoked_at
        is None
    )
    assert (
        await assign(client, url, task=tasks[1].id, instruction="Новая инструкция")
    ).status_code == 303
    assert (await start(client, url)).status_code == 303
    assert (
        await cycle_action(client, team, first_id, "withdraw", reason="Устарело")
    ).status_code == 409
    assert (await reply(client, team, t, text="Решение Ц1")).status_code == 303
    assert (await reply(client, team, tasks[1].id)).status_code == 303
    assert (
        await cycle_action(client, team, first_id, "decide", decision="approve")
    ).status_code == 409
    second_id = new["draft_cycle_id"]
    assert (
        await cycle_action(
            client, team, second_id, "decide", decision="return", resolution="Условие"
        )
    ).status_code == 303
    _, [first, second], [revision], answers = await rows(test_session_factory)
    assert (
        first.revision_id == second.revision_id == revision.id and revision.number == 1
    )
    assert second.number == 2 and answers[0].answered_at == tasks[0].answered_at
    assert (await close(client, team, url)).status_code == 303
    project, [one, two], _, _ = await rows(test_session_factory)
    assert project.closed_at and one.state == two.state == "returned_by_head"
    assert two.resolution == "Условие" and two.finished_at == second.finished_at


@pytest.mark.parametrize("stage", ["technical", "approval"])
async def test_withdraw_preserves_answers_and_transfer(
    client, team, test_session_factory, stage
):
    url, [a, b] = await ready(client, (-4, -5))
    cycle = close_data(await client.get(url))["cycle_id"]
    assert (await reply(client, team, a)).status_code == 303
    if stage == "approval":
        assert (await reply(client, team, b, "second")).status_code == 303
    _, [before], _, _ = await rows(test_session_factory)
    for reason in ("", " \r\n"):
        assert (
            await cycle_action(client, team, cycle, "withdraw", reason=reason)
        ).status_code == 422
    assert (
        await cycle_action(client, team, cycle, "withdraw", reason="Ошибка")
    ).status_code == 303
    assert (
        await cycle_action(client, team, cycle, "withdraw", reason="Ещё")
    ).status_code == 409
    _, [after], _, [first, second] = await rows(test_session_factory)
    assert after.state == "withdrawn" and after.submitted_at == before.submitted_at
    assert after.actor_id == -1 and after.resolution == "Ошибка"
    assert first.decision == "agree" and first.revoked_at is None
    if stage == "approval":
        assert second.revoked_at is None and after.submitted_at
    else:
        assert second.revoked_at == after.finished_at and second.decision is None


async def test_reuse_restore_and_kind(client, team, test_session_factory):
    url, [task] = await ready(client, launch=False)
    assert (await upload(client, url, "spec", "ТЗ.pdf")).status_code == 303
    contract, spec = documents(await client.get(url))
    assert (
        await assign(
            client,
            url,
            task=task,
            selection="selected",
            file_ids=[spec[1], contract[1]],
        )
    ).status_code == 303
    first = hidden(await client.get(url))["draft_cycle_id"]
    assert (await start(client, url)).status_code == 303
    assert (
        await cycle_action(client, team, first, "withdraw", reason="Уточнение")
    ).status_code == 303
    assert (await cycle_action(client, team, first, "repeat")).status_code == 303

    async def change(file, action, **fields):
        data = draft_data(await client.get(url))
        return await client.post(
            f"{url}/draft/files/{file}/{action}", data=data | fields
        )

    assert (await change(spec[1], "kind", document_kind="contract")).status_code == 409
    assert (await change(spec[1], "remove")).status_code == 303
    assert (await change(99999, "restore")).status_code == 404
    assert (await change(spec[1], "restore")).status_code == 303
    assert (await change(spec[1], "restore")).status_code == 404
    page = await client.get(url)
    second = hidden(page)["draft_cycle_id"]
    [new] = task_ids(page)
    assert (
        await assign(
            client, url, task=new, selection="selected", file_ids=[contract[1]]
        )
    ).status_code == 303
    assert (await start(client, url)).status_code == 303
    assert (
        await cycle_action(client, team, second, "withdraw", reason="Ещё")
    ).status_code == 303
    assert (await cycle_action(client, team, second, "repeat")).status_code == 303
    assert (await change(spec[1], "kind", document_kind="sla")).status_code == 303
    assert (await start(client, url)).status_code == 303
    _, [a, b, c], [r1, r2], tasks = await rows(test_session_factory)
    assert a.revision_id == b.revision_id == r1.id and c.revision_id == r2.id
    assert (a.number, b.number, c.number, r1.number, r2.number) == (1, 2, 3, 1, 2)
    async with test_session_factory() as s:
        assert (await s.get(RevisionFile, (r1.id, spec[1]))).document_kind == "spec"
        assert (await s.get(RevisionFile, (r2.id, spec[1]))).document_kind == "sla"
        assert await s.get(TaskFile, (tasks[-1].id, contract[1])) is not None
    history = (await client.get(url)).text.split('<ol class="timeline">')[1]
    for rid, kind in [(r1.id, "Техническое задание"), (r2.id, "SLA")]:
        link = download_url(rid, spec[1])
        assert f'{link}">ТЗ.pdf (Ф-{spec[1]}) · {kind}</a>' in history


async def test_replacements_and_disabled_answer(client, team, test_session_factory):
    url, [a, b, c] = await ready(client, (-4, -5, -6))
    first = close_data(await client.get(url))["cycle_id"]
    assert (await reply(client, team, a)).status_code == 303
    await disable(client, team, -4)
    await disable(client, team, -5)
    assert (await reply(client, team, c, "third")).status_code == 303
    _, [review], _, [one, two, three] = await rows(test_session_factory)
    assert review.state == "technical" and review.submitted_at is None
    assert one.answered_at and three.answered_at and two.answered_at is None
    assert (
        await cycle_action(client, team, first, "withdraw", reason="Нужна замена")
    ).status_code == 303
    assert (await cycle_action(client, team, first, "repeat")).status_code == 303
    copy = await client.get(url)
    x, y, z = task_ids(copy)
    assert (await start(client, url)).status_code == 422
    assert (await assign(client, url, -7, task=x)).status_code == 303
    assert (
        await client.post(
            f"{url}/draft/tasks/{y}/remove", data=draft_data(await client.get(url))
        )
    ).status_code == 303
    assert (await start(client, url)).status_code == 422
    async with test_session_factory.begin() as s:
        from app.users.models import User

        for uid in (-8, -9):
            s.add(
                User(
                    id=uid,
                    role="developer",
                    login=f"new{uid}",
                    name="Новый",
                    is_active=True,
                    password_hash="unused",
                )
            )
    assert (await assign(client, url, -8, instruction="Проверка")).status_code == 303
    assert (await assign(client, url, -9, task=z)).status_code == 303
    assert (await start(client, url)).status_code == 422
    assert (await assign(client, url, -6, instruction="Ещё")).status_code == 303
    assert (await start(client, url)).status_code == 303
    _, [before, after], _, tasks = await rows(test_session_factory)
    assert before.state == "withdrawn" and after.state == "technical"
    assert {t.developer_id for t in tasks if t.cycle_id == after.id} == {-6, -7, -8, -9}
    assert (
        tasks[0].answered_at == one.answered_at
        and tasks[1].revoked_at == before.finished_at
    )


@pytest.mark.parametrize(
    "stage", ["draft", "rework", "technical", "approval", "between"]
)
async def test_close_at_each_stage(client, team, test_session_factory, stage):
    url, [task] = await ready(client, launch=False)
    first = draft_data(await client.get(url))["draft_cycle_id"]
    if stage != "draft":
        assert (await start(client, url)).status_code == 303
    if stage == "approval":
        assert (await reply(client, team, task)).status_code == 303
    if stage in ("between", "rework"):
        assert (
            await cycle_action(client, team, first, "withdraw", reason="Отзыв")
        ).status_code == 303
    if stage == "rework":
        assert (await cycle_action(client, team, first, "repeat")).status_code == 303
    await sign_as(client, team, "manager")
    form = close_data(await client.get(url))
    assert (await close(client, team, url, "   ", data=form)).status_code == 422
    assert (await close(client, team, url, who="head", data=form)).status_code == 403
    assert (await close(client, team, url, who="other", data=form)).status_code == 404
    assert (
        await close(client, team, url, who="developer", data=form)
    ).status_code == 404
    if stage == "draft":
        await sign_as(client, team, "manager")
        assert (
            await assign(client, url, task=task, instruction="Изменено")
        ).status_code == 303
        assert (await close(client, team, url, data=form)).status_code == 409
        form = close_data(await client.get(url))
    _, previous, _, _ = await rows(test_session_factory)
    assert (await close(client, team, url, data=form)).status_code == 303
    assert (
        await close(client, team, url, "Другая причина", data=form)
    ).status_code == 409
    assert (await cycle_action(client, team, first, "repeat")).status_code == 409
    page = await client.get(url)
    assert (
        "Закрыта" in page.text
        and "Работа прекращена" in page.text
        and "/close" not in page.text
    )
    project, cycles, _, tasks = await rows(test_session_factory)
    assert (
        project.close_reason == "Работа прекращена"
        and project.closed_by_id == -1
        and project.closed_at
    )
    current = cycles[-1]
    if stage == "between":
        assert (
            current.state == "withdrawn"
            and current.finished_at == previous[-1].finished_at
        )
    else:
        assert current.state == "stopped" and current.finished_at == project.closed_at
        assert current.submitted_at == previous[-1].submitted_at
    if stage in ("draft", "rework"):
        assert current.started_at is current.number is tasks[-1].revoked_at is None
        assert "Версия черновика" in page.text
        assert (await reply(client, team, tasks[-1].id)).status_code == 404
    if stage == "technical":
        assert tasks[0].revoked_at == project.closed_at
        assert (
            await reply(client, team, task, decision="return", text="Запоздало")
        ).status_code == 303
        assert (
            await reply(client, team, task, decision="return", text="Запоздало")
        ).status_code == 303
        after, [cycle], _, [late] = await rows(test_session_factory)
        assert late.answered_at >= late.revoked_at and cycle.state == "stopped"
        assert (
            after.closed_at == project.closed_at == cycle.finished_at
            and after.close_reason == project.close_reason
        )
    if stage == "approval":
        assert tasks[0].decision == "agree" and tasks[0].revoked_at is None
        assert (
            await cycle_action(client, team, first, "decide", decision="approve")
        ).status_code == 409


@pytest.mark.parametrize("action", ["close", "approve"])
async def test_owner_disabled(client, team, test_session_factory, action):
    url, [task] = await ready(client)
    form = close_data(await client.get(url))
    await disable(client, team, -1)
    client.cookies.set("session", team["manager"])
    assert (await client.get(url)).status_code == 303
    assert (await close(client, team, url, who="other", data=form)).status_code == 404
    if action == "close":
        assert (await close(client, team, url, who="head")).status_code == 303
        project, [cycle], _, _ = await rows(test_session_factory)
        assert (
            project.closed_by_id == -3
            and project.owner_id == -1
            and cycle.state == "stopped"
        )
    else:
        assert (await reply(client, team, task)).status_code == 303
        assert (
            await cycle_action(
                client, team, form["cycle_id"], "decide", decision="approve"
            )
        ).status_code == 303
        project, [cycle], _, _ = await rows(test_session_factory)
        assert (
            project.closed_at is None
            and project.owner_id == -1
            and cycle.state == "approved"
        )


async def test_k1_three_cycles_two_revisions(
    client, team, test_session_factory, store, at
):
    url = await create(
        client,
        name="Перенос личного кабинета на новый сервер",
        customer_name="ООО «Меридиан»",
    )
    assert (await upload(client, url)).status_code == 303
    old, new = pdf("first"), pdf("replacement")
    assert (await upload(client, url, "spec", "ТЗ.pdf", old)).status_code == 303
    contract, spec = documents(await client.get(url))
    for dev, instruction, doc in [
        (-4, "п. 3.2 ТЗ", spec),
        (-5, "п. 4.2 договора", contract),
    ]:
        assert (
            await assign(
                client,
                url,
                dev,
                instruction=instruction,
                selection="selected",
                file_ids=[doc[1]],
            )
        ).status_code == 303
    at("2026-11-18T09:00")
    cid = hidden(await client.get(url))["draft_cycle_id"]
    assert (await start(client, url)).status_code == 303
    at("2026-11-18T09:30")
    assert (
        await cycle_action(client, team, cid, "withdraw", reason="Ошибка в пункте")
    ).status_code == 303
    assert (await cycle_action(client, team, cid, "repeat")).status_code == 303
    at("2026-11-18T10:00")
    second = await client.get(url)
    cid = hidden(second)["draft_cycle_id"]
    data, pause = task_ids(second)
    assert (
        await assign(
            client, url, task=data, instruction="п. 3.3 ТЗ", due_at="2026-11-18T11:00"
        )
    ).status_code == 303
    assert (
        await assign(client, url, -5, task=pause, due_at="2026-11-18T13:15")
    ).status_code == 303
    assert (await start(client, url)).status_code == 303
    at("2026-11-18T10:20")
    internal = "Сверить приложения с заказчиком"
    assert (
        await client.post(
            f"/revisions/{spec[0]}/notes",
            data=note_data(await client.get(url), internal),
        )
    ).status_code == 303
    at("2026-11-18T11:00")
    assert (
        await reply(client, team, data, decision="return", text="Нет вложений")
    ).status_code == 303
    assert (await cycle_action(client, team, cid, "repeat")).status_code == 303
    third = await client.get(url)
    cid = hidden(third)["draft_cycle_id"]
    a, b = task_ids(third)
    assert (
        await upload(client, url, "spec", "ТЗ.pdf", new, replace=spec[1])
    ).status_code == 303
    assert (await start(client, url)).status_code == 422
    pair = documents(await client.get(url))[-1]
    assert (
        await assign(client, url, task=a, selection="selected", file_ids=[spec[1]])
    ).status_code == 422
    assert (
        await assign(client, url, task=a, selection="selected", file_ids=[pair[1]])
    ).status_code == 303
    for dev, task in [(-4, a), (-5, b)]:
        assert (
            await assign(client, url, dev, task=task, due_at="2026-11-18T14:00")
        ).status_code == 303
    at("2026-11-18T13:00")
    assert (await start(client, url)).status_code == 303
    at("2026-11-18T13:05")
    assert (
        await reply(client, team, pause, "second", text="Позднее")
    ).status_code == 303
    assert (
        await reply(client, team, data, decision="return", text="Нет вложений")
    ).status_code == 303
    await sign_as(client, team, "manager")
    assert "Получено 0 ответов из 2" in (await client.get(url)).text
    at("2026-11-18T13:30")
    assert (await reply(client, team, a)).status_code == 303
    await sign_as(client, team, "head")
    assert "Получен 1 ответ из 2" in (await client.get(url)).text
    at("2026-11-18T14:10")
    assert (await reply(client, team, b, "second")).status_code == 303
    at("2026-11-18T15:00")
    assert (
        await cycle_action(
            client, team, cid, "decide", decision="approve", resolution="Принято"
        )
    ).status_code == 303
    card = await client.get(url)
    assert "Утверждено" in card.text
    for value in (
        "<dd>3</dd>",
        "<dd>6 ч</dd>",
        "<dd>3 ч 30 мин</dd>",
        "<dd>2 ч 30 мин</dd>",
        "У руководителя · 50 мин",
    ):
        assert value in card.text
    report = await client.get("/reports?month=2026-11")
    assert all(v in report.text for v in ("1 из 2", "2 из 3", "50 %", "66,7 %"))
    for who in ("manager", "head"):
        await sign_as(client, team, who)
        history = (await client.get(url)).text.split('<ol class="timeline">')[1]
        assert all(
            term in history
            for term in [
                "Внутренняя заметка",
                internal,
                "Технический возврат",
                "Нет вложений",
                "Поручение отозвано",
                "Запоздалый ответ",
                "Позднее",
                "Принято",
                "п. 3.2 ТЗ",
                "п. 3.3 ТЗ",
                download_url(*spec),
            ]
        )
        assert history.index("Поручение отозвано") < history.index("Позднее")
    approved = documents(card)
    assert [f for r, f in approved] == [contract[1], pair[1]]
    assert (await client.get(download_url(*spec))).content == old
    assert (await client.get(download_url(*approved[1]))).content == new
    _, cycles, revisions, tasks = await rows(test_session_factory)
    assert len(list(store.iterdir())) == 3 and len(tasks) == 6 and len(revisions) == 2
    assert [c.state for c in cycles] == [
        "withdrawn",
        "returned_by_developer",
        "approved",
    ]
    assert [c.revision_id for c in cycles] == [
        revisions[0].id,
        revisions[0].id,
        revisions[1].id,
    ]
    assert (
        tasks[3].answered_at >= tasks[3].revoked_at
        and tasks[3].cycle_id == cycles[1].id
    )
    at("2026-11-18T15:05")
    assert (await reply(client, team, tasks[0].id, text="Ещё позже")).status_code == 303
    own = (await client.get(f"/tasks/{a}")).text
    assert "Позднее" in own and "Ещё позже" in own
    assert all(
        value not in own
        for value in (internal, "Принято", "Ошибка в пункте", "Внутренняя заметка")
    )
    _, current, _, answers = await rows(test_session_factory)
    assert (
        answers[0].answered_at >= cycles[2].finished_at
        and answers[0].revoked_at == cycles[0].finished_at
    )
    assert (
        current[-1].finished_at == cycles[-1].finished_at
        and current[-1].revision_id == revisions[1].id
    )
    assert current[-1].resolution == "Принято"
