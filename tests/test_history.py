import re
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.time import local, now
from app.projects.models import Project
from app.reviews.models import ReviewCycle, ReviewTask
from app.revisions.models import RevisionNote
from app.users.models import User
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


async def test_private_note_replay_and_visibility(client, team, test_session_factory):
    url, [task] = await ready(client, launch=False)
    page = await client.get(url)
    [(rid, _)] = documents(page)
    post = f"/revisions/{rid}/notes"
    forged = dict(csrf=hidden(page)["csrf"], form_id=str(uuid4()), body="В подготовке")
    assert (
        post not in page.text
        and (await client.post(post, data=forged)).status_code == 404
    )
    assert (await start(client, url)).status_code == 303
    card = await client.get(url)
    form = note_data(card, "  Закрытая встреча\r\n<текст>  ")
    for changes, status in [
        (dict(body=" \r\n"), 422),
        (dict(author_id=-2), 422),
        (dict(csrf="неверно"), 403),
        (dict(form_id="x"), 422),
    ]:
        assert (await client.post(post, data=form | changes)).status_code == status

    developer = await sign_as(client, team, "developer")
    own = f"/tasks/{task}"
    before = await client.get(own)
    for endpoint in [post, "/revisions/2147483647/notes"]:
        denied = await client.post(endpoint, data=form | dict(csrf=developer))
        assert denied.status_code == 404 and "встреча" not in denied.text
    for login, status in [("other", 404), ("head", 403)]:
        csrf = await sign_as(client, team, login)
        assert (
            await client.post(post, data=form | dict(csrf=csrf))
        ).status_code == status

    await sign_as(client, team, "manager")
    saved = await client.post(post, data=form)
    assert saved.status_code == 303 and url + "#note-" in saved.headers["location"]
    replay = await client.post(post, data=form | dict(body="Подмена"))
    assert replay.status_code == 409 and saved.headers["location"] in replay.text
    again = note_data(await client.get(url), form["body"])
    assert again["form_id"] != form["form_id"]
    assert (await client.post(post, data=again)).status_code == 303

    await sign_as(client, team, "developer")
    assert (await client.get(own)).content == before.content
    assert (await client.get(url)).status_code == 404
    assert "встреча" not in (await client.get("/tasks")).text
    async with test_session_factory() as s:
        notes = (await s.scalars(select(RevisionNote))).all()
        assert len(notes) == 2 and all(
            n.body == "Закрытая встреча\n<текст>" for n in notes
        )
        assert (await s.get(ReviewTask, task)).answered_at is None
    for login in ["head", "manager"]:
        await sign_as(client, team, login)
        result = await client.get(url)
        assert result.text.count("Закрытая встреча\n&lt;текст&gt;") == 2
        assert "Подмена" not in result.text
    assert (await close(client, team, url)).status_code == 303
    replay = await client.post(post, data=form)
    assert replay.status_code == 409 and saved.headers["location"] in replay.text
    assert (
        await client.post(post, data=form | dict(form_id=str(uuid4())))
    ).status_code == 409
    assert 'name="body"' not in (await client.get(url)).text


async def test_note_constraints(client, team, test_session_factory):
    url, _ = await ready(client)
    [(rid, _)] = documents(await client.get(url))
    data = dict(
        revision_id=rid, author_id=-1, form_id=uuid4(), body="Запись", created_at=now()
    )
    async with test_session_factory.begin() as s:
        s.add(RevisionNote(**data))
        await s.flush()
        for changes, code, name in [
            ({}, "23505", "uq_revision_notes_author_id_form_id"),
            (dict(body=" "), "23514", "ck_revision_notes_body"),
            (dict(author_id=999999), "23503", "fk_revision_notes_author_id_users"),
            (
                dict(revision_id=999999),
                "23503",
                "fk_revision_notes_revision_id_revisions",
            ),
        ]:
            with pytest.raises(IntegrityError) as caught:
                async with s.begin_nested():
                    s.add(
                        RevisionNote(
                            **(
                                data
                                | ({"form_id": uuid4()} if changes else {})
                                | changes
                            )
                        )
                    )
                    await s.flush()
            assert caught.value.orig.sqlstate == code
            assert caught.value.orig.__cause__.constraint_name == name


async def test_replacement_access_only_through_second_revision(
    client, team, test_session_factory
):
    url, _ = await ready(client, (-4, -5), launch=False)
    assert (await upload(client, url, "spec", "ТЗ.pdf", pdf("Р1"))).status_code == 303
    first = await client.get(url)
    c1 = hidden(first)["draft_cycle_id"]
    contract, spec = documents(first)
    assert (await start(client, url)).status_code == 303
    assert (
        await cycle_action(client, team, c1, "withdraw", reason="Служебное уточнение")
    ).status_code == 303
    assert (await cycle_action(client, team, c1, "repeat")).status_code == 303
    draft = await client.get(url)
    c2 = hidden(draft)["draft_cycle_id"]
    t, late = task_ids(draft)
    assert (await start(client, url)).status_code == 303
    assert (
        await reply(client, team, t, decision="return", text="Уточнить состав")
    ).status_code == 303
    await sign_as(client, team, "manager")
    card = await client.get(url)
    assert (
        await client.post(
            f"/revisions/{spec[0]}/notes", data=note_data(card, "Тайная запись")
        )
    ).status_code == 303
    await disable(client, team, -4)
    assert (await cycle_action(client, team, c2, "repeat")).status_code == 303
    draft = await client.get(url)
    new, _ = task_ids(draft)
    assert (
        await assign(client, url, -6, task=new, instruction="Заново проверить состав")
    ).status_code == 303
    assert (
        await upload(client, url, "spec", "ТЗ.pdf", pdf("Р2"), replace=spec[1])
    ).status_code == 303
    current = documents(await client.get(url))
    assert (await start(client, url)).status_code == 303
    assert (
        await reply(client, team, late, "second", text="После отзыва")
    ).status_code == 303
    async with test_session_factory() as s:
        stamp = local((await s.get(ReviewTask, t)).answered_at).strftime(
            "%d.%m.%Y %H:%M"
        )
    await sign_as(client, team, "third")
    page = await client.get(f"/tasks/{new}")
    for value in [
        "Уточнить состав",
        "developer",
        stamp,
        "Редакция 1 · Цикл 2",
        "Запоздалый ответ",
        "После отзыва",
    ]:
        assert value in page.text
    assert not any(
        v in page.text for v in ("Тайная запись", "Служебное уточнение", "Поручение -5")
    )
    assert documents(page) == current
    assert current[0][1] == contract[1] and current[0][0] != contract[0]
    for key in [contract, spec, (current[0][0], spec[1])]:
        assert (await client.get(download_url(*key))).status_code == 404
    for key in current:
        assert (await client.get(download_url(*key))).status_code == 200
    assert (await client.get(f"/tasks/{t}")).status_code == 404
    client.cookies.set("session", team["developer"])
    assert (await client.get(f"/tasks/{t}")).status_code == 303


async def test_history_boundary_only_moves_after_launch(
    client, team, test_session_factory
):
    url, [t] = await ready(client)
    [(rid, fid)] = documents(await client.get(url))
    assert (
        await reply(client, team, t, decision="return", text="Первый возврат")
    ).status_code == 303
    # Вручную добавляем два цикла без исходного исполнителя, чтобы проверить границу видимости.
    async with test_session_factory.begin() as s:
        pid = await s.scalar(select(Project.id))
        stamp = now()
        for number in [2, 3]:
            cycle = ReviewCycle(
                project_id=pid,
                revision_id=rid,
                number=number,
                state="returned_by_developer",
                started_at=stamp,
                finished_at=stamp,
            )
            s.add(cycle)
            await s.flush()
            other = ReviewTask(
                cycle_id=cycle.id,
                developer_id=-5,
                instruction="Чужая проверка",
                decision="return",
                answer_text=f"Причина {number}",
                answered_at=stamp,
            )
            s.add(other)
    own = f"/tasks/{t}"
    before = await client.get(own)
    assert "Первый возврат" in before.text and "Причина" not in before.text
    assert (await client.get(download_url(rid, fid))).status_code == 200
    assert (await client.get(f"/tasks/{other.id}")).status_code == 404
    assert (await cycle_action(client, team, cycle.id, "repeat")).status_code == 303
    assert (
        await assign(client, url, instruction="Повторное поручение")
    ).status_code == 303
    current = await client.get(url)
    new = task_ids(current)[-1]
    await sign_as(client, team, "developer")
    assert (await client.get(own)).content == before.content
    assert (await client.get(f"/tasks/{new}")).status_code == 404
    await sign_as(client, team, "manager")
    assert (await start(client, url)).status_code == 303
    await sign_as(client, team, "developer")
    for path in [own, f"/tasks/{new}"]:
        page = (await client.get(path)).text
        assert page.index("Причина 2") < page.index("Причина 3")
        assert "Чужая проверка" not in page
    assert "Редакция 1 · Цикл 4" in (await client.get(f"/tasks/{new}")).text


async def test_namesakes_in_assignments_history_and_approvals(
    client, team, test_session_factory
):
    async with test_session_factory.begin() as s:
        for employee in (-4, -5):
            (await s.get(User, employee)).name = "Иван Иванов"
    url, tasks = await ready(client, (-4, -5), launch=False)
    for developer, task in zip((-4, -5), tasks, strict=True):
        assert (
            await assign(
                client, url, developer, task=task, instruction="Проверить срок"
            )
        ).status_code == 303
    assert (await start(client, url)).status_code == 303
    for task, who in zip(tasks, ("developer", "second"), strict=True):
        assert (
            await reply(client, team, task, who, text="Проверено")
        ).status_code == 303
    for role in ("manager", "head"):
        await sign_as(client, team, role)
        card, history = (await client.get(url)).text.split('<ol class="timeline">')
        for developer, task in zip((-4, -5), tasks, strict=True):
            label = f"Иван Иванов · ID {developer}"
            assert label in card and f"Задание № {task}" in card
            events = [
                row for row in history.split("</li>") if f"Задание № {task}" in row
            ]
            assert len(events) == 2 and all(label in row for row in events)
    queue = (await client.get("/approvals")).text
    for developer in (-4, -5):
        assert f"Иван Иванов · ID {developer}" in queue
    await sign_as(client, team, "developer")
    own = (await client.get(f"/tasks/{tasks[0]}")).text
    assert "ID -5" not in own


async def test_close_precedes_late_answers_at_same_instant(client, team, at):
    at("2026-11-18T12:00")
    url, [first, second] = await ready(client, (-4, -5))
    at("2026-11-18T12:30")
    assert (await close(client, team, url)).status_code == 303
    assert (await reply(client, team, first, text="После закрытия")).status_code == 303
    assert (await reply(client, team, second, "second")).status_code == 303
    await sign_as(client, team, "manager")
    history = (await client.get(url)).text.split('<ol class="timeline">')[1]
    assert history.count("Запоздалый ответ") == 2
    assert (
        history.index("Проверка остановлена")
        < history.rindex("Поручение отозвано")
        < history.index("Проект закрыт")
        < history.index("Запоздалый ответ")
    )


async def test_progress_collaboration_and_tied_events(
    client, team, test_session_factory
):
    url, [first, second] = await ready(client, (-4, -5), launch=False)
    rid, fid = documents(await client.get(url))[0]
    content = "Проверьте раздел\n" + ("БезПробелов" * 26) + "<script>alert(1)</script>"
    assert (
        await assign(
            client,
            url,
            -5,
            task=second,
            instruction=content,
            selection="selected",
            file_ids=[fid],
        )
    ).status_code == 303
    cid = hidden(await client.get(url))["draft_cycle_id"]
    assert (await start(client, url)).status_code == 303
    assert (
        await reply(client, team, first, text="Первый комментарий")
    ).status_code == 303
    assert "Первый комментарий" in (await client.get(f"/tasks/{first}")).text
    await sign_as(client, team, "second")
    own = f"/tasks/{second}"
    assert "Первый комментарий" not in (await client.get(own)).text
    await sign_as(client, team, "head")
    page = (await client.get(url)).text
    assert (
        page.index("Получен 1 ответ из 2")
        < page.index("Поручения")
        < page.index('id="bundle"')
        < page.index('id="history"')
    )
    tasks = re.findall(r'<article class="task-row">(.*?)</article>', page, re.S)
    assert len(tasks) == 2
    assert "Ожидает ответа" in tasks[0] and "Первый комментарий" in tasks[1]
    assert download_url(rid, fid) in tasks[0] and "Проверьте раздел" in tasks[0]
    assert (
        "<script>alert" not in page
        and "&lt;script&gt;" in page
        and '<details class="excerpt">' in page
    )
    assert (
        await reply(client, team, second, "second", text="Второй комментарий")
    ).status_code == 303
    assert "Первый комментарий" not in (await client.get(own)).text
    assert (
        await cycle_action(
            client,
            team,
            cid,
            "decide",
            decision="approve",
            resolution="Только для руководства",
        )
    ).status_code == 303
    async with test_session_factory.begin() as s:
        cycle = await s.get(ReviewCycle, int(cid))
        cycle.submitted_at = cycle.finished_at = cycle.started_at
        for tid in [first, second]:
            (await s.get(ReviewTask, tid)).answered_at = cycle.started_at
    for login in ["head", "manager"]:
        await sign_as(client, team, login)
        page = await client.get(url)
        assert page.content == (await client.get(url)).content
        timeline = page.text.split('<ol class="timeline">')[1]
        assert (
            timeline.index("Начата техническая")
            < timeline.index("Выдано поручение")
            < timeline.index("Первый комментарий")
            < timeline.index("Второй комментарий")
            < timeline.index("Передано на утверждение")
            < timeline.index("Комплект утверждён")
            < timeline.index("Только для руководства")
        )
    await sign_as(client, team, "second")
    page = (await client.get(own)).text
    assert "Первый комментарий" in page and "Только для руководства" not in page
    assert "резолюци" not in page.lower() and "Комплект утверждён" not in page


async def link(client, newer, older, data=None):
    if data is None:
        data = draft_data(await client.get(newer))
    return await client.post(
        newer + "/predecessor", data=data | dict(predecessor_id=older.split("/")[-1])
    )


async def test_predecessor_constraints_and_links(client, team, test_session_factory):
    first = await create(client, name="Первый")
    second = await create(client, name="Второй")
    third = await create(client, name="Третий")
    assert (await link(client, second, first)).status_code == 409
    assert (await close(client, team, first)).status_code == 303
    assert (await close(client, team, third)).status_code == 303
    original = draft_data(await client.get(second))
    for other in [second, third]:
        assert (await link(client, second, other, original)).status_code == 409
    await sign_as(client, team, "head")
    assert (
        await link(
            client,
            second,
            first,
            original | dict(csrf=hidden(await client.get(second))["csrf"]),
        )
    ).status_code == 403
    await sign_as(client, team, "manager")
    assert (
        await client.post(
            second + "/draft", data=original | dict(customer_name="Новый")
        )
    ).status_code == 303
    assert (await link(client, second, first, original)).status_code == 409
    assert (await link(client, second, first)).status_code == 303
    updated = await client.get(second)
    assert hidden(updated)["draft_version"] == "3" and first in updated.text
    assert second in (await client.get(first)).text
    assert (await link(client, second, first)).status_code == 409
    fourth = await create(client)
    assert (await link(client, fourth, first)).status_code == 303
    assert (await link(client, fourth, third)).status_code == 409
    async with test_session_factory() as s:
        final = await s.get(Project, int(fourth.split("/")[-1]))
        assert (
            final.predecessor_id == int(first.split("/")[-1])
            and final.draft_version == 2
        )
        assert final.customer_name is final.name is None


async def test_predecessor_cross_manager_no_disclosure(client, team):
    older, [task] = await ready(client)
    page = await client.get(older)
    cid = close_data(page)["cycle_id"]
    file_url = download_url(*documents(page)[0])
    assert (await reply(client, team, task)).status_code == 303
    assert (
        await cycle_action(
            client, team, cid, "decide", decision="approve", resolution="Старый итог"
        )
    ).status_code == 303
    await sign_as(client, team, "other")
    newer = await create(client, name="Новый заказ")
    assert "Проверка условий" not in (await client.get(newer)).text
    assert (await link(client, newer, older)).status_code == 404
    await sign_as(client, team, "head")
    assert (await link(client, newer, older)).status_code == 303
    assert (
        older in (await client.get(newer)).text
        and newer in (await client.get(older)).text
    )
    await sign_as(client, team, "other")
    page = await client.get(newer)
    assert hidden(page)["draft_version"] == "2" and not documents(page)
    assert not any(
        v in page.text
        for v in (
            older + '"',
            "Проверка условий",
            "Предыдущий проект",
            "Старый итог",
            file_url,
        )
    )
    assert (await client.get(older)).status_code == 404 and (
        await client.get(file_url)
    ).status_code == 404
    await sign_as(client, team, "manager")
    old_card = await client.get(older)
    assert not any(
        v in old_card.text for v in (newer + '"', "Новый заказ", "Продолжение")
    )
    assert (
        "Старый итог" in old_card.text and (await client.get(newer)).status_code == 404
    )
    assert (await client.get(file_url)).status_code == 200
    active, [unused] = await ready(client)
    assert (
        await link(
            client,
            active,
            older,
            dict(draft_cycle_id=1, draft_version=1, csrf=hidden(old_card)["csrf"]),
        )
    ).status_code == 409
    assert (
        await cycle_action(
            client,
            team,
            close_data(await client.get(active))["cycle_id"],
            "withdraw",
            reason="Стоп",
        )
    ).status_code == 303
    assert (
        await cycle_action(
            client, team, close_data(await client.get(active))["cycle_id"], "repeat"
        )
    ).status_code == 303
    assert (await link(client, active, older)).status_code == 409
