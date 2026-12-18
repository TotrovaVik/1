from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from app.core.errors import ConflictError
from app.reviews.models import ReviewCycle, ReviewTask
from app.reviews.repository import ReviewRepository
from app.users.models import User
from tests.helpers import assign, disable, ready, reply, sign_as, start


async def state(factory):
    async with factory() as s:
        cycle = await s.scalar(select(ReviewCycle).order_by(ReviewCycle.id))
        tasks = list(
            await s.scalars(
                select(ReviewTask)
                .where(ReviewTask.cycle_id == cycle.id)
                .order_by(ReviewTask.id)
            )
        )
        return cycle, tasks


@pytest.mark.parametrize(
    ("time", "delay"), [("13:30:01", "1 с"), ("13:30:00.000001", "менее секунды")]
)
async def test_deadline_and_response_include_seconds(client, team, at, time, delay):
    at("2026-11-18T12:00")
    url, [first, second] = await ready(client, (-4, -5), launch=False)
    for employee, task in [(-4, first), (-5, second)]:
        assert (
            await assign(client, url, employee, task=task, due_at="2026-11-18T13:30")
        ).status_code == 303
    assert (await start(client, url)).status_code == 303
    at("2026-11-18T13:30:00")
    assert (await reply(client, team, first)).status_code == 303
    on_time = (await client.get(f"/tasks/{first}")).text
    assert "13:30:00" in on_time and "Срок пропущен" not in on_time
    at(f"2026-11-18T{time}")
    assert (await reply(client, team, second, "second")).status_code == 303
    own = (await client.get(f"/tasks/{second}")).text
    await sign_as(client, team, "manager")
    card, history = (await client.get(url)).text.split('<ol class="timeline">')
    for view in (own, card, history):
        assert "13:30:00" in view and time[:8] in view
    for view in (own, card):
        assert view.count("Срок пропущен") == 1
        assert f"Срок пропущен · {delay}" in view


async def test_agree_replay_and_submit(client, team, test_session_factory):
    url, [a, b] = await ready(client, (-4, -5))
    response = await reply(
        client, team, a, text="  Первая строка\r\nСрок  подходит.   "
    )
    assert response.status_code == 303
    own = await client.get(response.headers["location"])
    assert "Ответ сохранён" in own.text and "Первая строка\nСрок  подходит." in own.text
    assert 'name="decision"' not in own.text
    cycle, [first, second] = await state(test_session_factory)
    assert (
        first.decision == "agree" and first.answered_at and second.answered_at is None
    )
    assert cycle.state == "technical" and cycle.submitted_at is None
    await sign_as(client, team, "head")
    card = await client.get(url)
    assert "Получен 1 ответ из 2" in card.text and "Срок  подходит" in card.text
    assert "/decide" not in card.text
    await sign_as(client, team, "second")
    assert "Срок  подходит" not in (await client.get(f"/tasks/{b}")).text
    assert (await reply(client, team, b, "second", text=" \r\n")).status_code == 303
    before, [first_after, second_after] = await state(test_session_factory)
    assert (
        before.state == "approval" and before.submitted_at == second_after.answered_at
    )
    assert (
        before.actor_id
        is before.finished_at
        is before.resolution
        is second_after.answer_text
        is None
    )
    assert first_after.answered_at == first.answered_at
    assert (
        await reply(client, team, a, text="Первая строка\nСрок  подходит.\n")
    ).status_code == 303
    assert (await reply(client, team, b, "second")).status_code == 303
    for decision, text in [
        ("agree", "первая строка\nСрок  подходит."),
        ("agree", "Первая строка\nСрок подходит."),
        ("return", first.answer_text),
    ]:
        assert (
            await reply(client, team, a, decision=decision, text=text)
        ).status_code == 409
    final, [one, two] = await state(test_session_factory)
    assert final.submitted_at == before.submitted_at and final.state == "approval"
    assert (one.developer_id, one.answered_at, one.answer_text) == (
        -4,
        first.answered_at,
        first.answer_text,
    )
    assert two.answered_at == second_after.answered_at
    await disable(client, team, -4)
    async with test_session_factory() as s:
        assert not (await s.get(User, -4)).is_active
        assert (await s.get(ReviewTask, a)).answered_at == first.answered_at
    client.cookies.set("session", team["developer"])
    assert (await client.get(f"/tasks/{a}")).status_code == 303


async def test_return_preserves_prior_answers_and_marks_late(
    client, team, test_session_factory
):
    url, [a, b, c] = await ready(client, (-4, -5, -6), launch=False)
    assert (
        await assign(client, url, task=a, due_at="2020-04-04T10:00")
    ).status_code == 303
    assert (
        await assign(client, url, -6, task=c, due_at="2099-12-01T10:00")
    ).status_code == 303
    assert (await start(client, url)).status_code == 303
    assert (await reply(client, team, a)).status_code == 303
    assert "Срок пропущен" in (await client.get(f"/tasks/{a}")).text
    for text in ("", " \t\r\n "):
        assert (
            await reply(client, team, b, "second", "return", text)
        ).status_code == 422
    cycle, rows = await state(test_session_factory)
    assert cycle.state == "technical" and all(row.revoked_at is None for row in rows)
    assert rows[1].decision is None
    reason = "В п. 4 не указан перерыв"
    assert (await reply(client, team, b, "second", "return", reason)).status_code == 303
    cycle, [first, second, third] = await state(test_session_factory)
    assert (
        cycle.state == "returned_by_developer"
        and cycle.finished_at == second.answered_at == third.revoked_at
    )
    assert cycle.submitted_at is cycle.actor_id is cycle.resolution is None
    assert first.decision == "agree" and first.answered_at > first.due_at
    assert first.revoked_at is second.revoked_at is third.answered_at is None
    assert second.answer_text == reason
    assert (
        await reply(client, team, c, "third", "return", "Другое замечание")
    ).status_code == 303
    late = await client.get(f"/tasks/{c}")
    assert "Запоздалый ответ" in late.text and "не меняет итог" in late.text
    after, [_, author, late] = await state(test_session_factory)
    assert after.finished_at == cycle.finished_at and after.state == cycle.state
    assert author.answer_text == reason and late.revoked_at == after.finished_at
    assert late.answered_at >= late.revoked_at and late.answered_at < late.due_at
    assert (
        await reply(client, team, c, "third", "return", "  Другое замечание\n")
    ).status_code == 303
    assert (await reply(client, team, c, "third")).status_code == 409
    assert (await reply(client, team, b, "second", "return", reason)).status_code == 303
    final, tasks = await state(test_session_factory)
    assert (
        final.finished_at == cycle.finished_at
        and tasks[2].answered_at == late.answered_at
    )
    await sign_as(client, team, "manager")
    card = await client.get(url)
    assert "Получено 2 ответа из 3" in card.text and "Запоздалый ответ" in card.text


async def test_answer_access_and_forged_commands(client, team, test_session_factory):
    url, [a] = await ready(client, launch=False)
    assert (await reply(client, team, a)).status_code == 404
    await sign_as(client, team, "manager")
    assert (await start(client, url)).status_code == 303
    for who in ("head", "manager", "other", "second"):
        assert (await reply(client, team, a, who)).status_code == 404
    assert (await reply(client, team, a, csrf="other")).status_code == 403
    no_token = await client.post(f"/tasks/{a}/answer", data=dict(decision="agree"))
    assert no_token.status_code == 403
    for changes in (
        dict(developer_id=-4),
        dict(author=-4),
        dict(late="true"),
        dict(answered_at="2020-01-01"),
        dict(state="approved"),
        dict(decision="approve"),
    ):
        assert (await reply(client, team, a, **changes)).status_code == 422
    cycle, [task] = await state(test_session_factory)
    assert cycle.state == "technical" and task.answered_at is None
    assert (await reply(client, team, a)).status_code == 303
    assert (await reply(client, team, a, "second")).status_code == 404
    cycle, [task] = await state(test_session_factory)
    assert cycle.state == "approval" and cycle.submitted_at == task.answered_at


async def test_failure_after_last_answer(
    client, team, test_session_factory, monkeypatch
):
    _, [a] = await ready(client)

    async def fail(self, cycle, at):
        assert (await self._session.scalar(select(ReviewTask.answered_at))) == at
        raise ConflictError("Сбой передачи")

    with monkeypatch.context() as change:
        change.setattr(ReviewRepository, "submit", fail)
        assert (await reply(client, team, a)).status_code == 409
    cycle, [task] = await state(test_session_factory)
    assert (
        cycle.state == "technical"
        and cycle.submitted_at is task.decision is task.answered_at is None
    )
    assert (await reply(client, team, a)).status_code == 303
    cycle, [task] = await state(test_session_factory)
    assert cycle.state == "approval" and cycle.submitted_at == task.answered_at


async def test_historical_late_after_approval(client, team, test_session_factory):
    _, [a] = await ready(client)
    at = datetime.now(UTC)
    async with test_session_factory.begin() as s:
        cycle = await s.scalar(select(ReviewCycle))
        task = await s.get(ReviewTask, a)
        cycle.state = "withdrawn"
        cycle.finished_at = task.revoked_at = at
        cycle.actor_id = -1
        cycle.resolution = "Уточнение"
        await s.flush()
        approved = ReviewCycle(
            project_id=cycle.project_id,
            revision_id=cycle.revision_id,
            number=2,
            state="approved",
            started_at=at,
            submitted_at=at,
            finished_at=at,
            actor_id=-3,
            resolution="Утверждено",
        )
        s.add(approved)
        await s.flush()
        s.add(
            ReviewTask(
                cycle_id=approved.id,
                developer_id=-4,
                decision="agree",
                answered_at=at,
                instruction="Проверка",
            )
        )
    assert (
        await reply(client, team, a, decision="return", text="После утверждения")
    ).status_code == 303
    async with test_session_factory() as s:
        old = await s.get(ReviewTask, a)
        assert old.revoked_at == at and old.answered_at >= at
        saved = await s.get(ReviewCycle, approved.id)
        assert (
            saved.state,
            saved.resolution,
            saved.finished_at,
            saved.revision_id,
        ) == ("approved", "Утверждено", at, cycle.revision_id)
        assert (
            await s.scalar(select(ReviewTask).where(ReviewTask.cycle_id == approved.id))
        ).decision == "agree"
