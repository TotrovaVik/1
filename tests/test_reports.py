import re
from datetime import UTC, datetime, timedelta

import pytest

from app.core.errors import InvalidAction
from app.core.time import local, now
from app.reports.service import Share, month_bounds
from tests.helpers import (
    assign,
    close,
    close_data,
    create,
    cycle_action,
    hidden,
    ready,
    reply,
    sign_as,
    start,
    task_ids,
    upload,
)


async def report(client, month="2026-04"):
    r = await client.get("/reports", params={"month": month})
    assert r.status_code == 200 and f'value="{month}"' in r.text
    return re.findall(r'<div class="fraction">(.*?)</div>', r.text)


async def metrics(client, url):
    page = await client.get(url)
    assert page.status_code == 200
    return re.findall(r"<dd>(.*?)</dd>", page.text.split('class="project-metrics"')[1])


def test_month_bounds_and_empty_share(test_database_url):
    assert month_bounds("2026-12") == (
        datetime(2026, 11, 30, 21, tzinfo=UTC),
        datetime(2026, 12, 31, 21, tzinfo=UTC),
    )
    lo, hi = month_bounds("2024-02")
    assert hi - lo == timedelta(days=29)
    for invalid in (
        "0000-01",
        "0001-01",
        "9999-12",
        "2026-00",
        "2026-13",
        "2026-1",
        "2026-12-01",
        "2026-03 ",
        "",
    ):
        with pytest.raises(InvalidAction):
            month_bounds(invalid)
    assert Share(0, 0).value is None and Share(0, 0).label == "Нет данных"
    assert Share(0, 1).value == 0 and Share(0, 1).label == "0 %"
    assert Share(1, 3).label == "33,3 %" and Share(2, 3).label == "66,7 %"


@pytest.mark.parametrize("withdrawn", [False, True])
async def test_k2_intervals_and_weighted_outcomes(client, team, at, withdrawn):
    at("2026-04-15T10:00")
    url, [first, _] = await ready(client, (-4, -5))
    cid = close_data(await client.get(url))["cycle_id"]
    at("2026-04-15T11:00")
    assert (
        await reply(client, team, first, decision="return", text="Уточнение")
    ).status_code == 303
    assert (await cycle_action(client, team, cid, "repeat")).status_code == 303
    assert await metrics(client, url) == ["1"]
    if withdrawn:
        at("2026-04-15T12:00")
        assert (await start(client, url)).status_code == 303
        cid = close_data(await client.get(url))["cycle_id"]
        at("2026-04-15T12:30")
        assert (
            await cycle_action(client, team, cid, "withdraw", reason="Уточнение")
        ).status_code == 303
        assert (await cycle_action(client, team, cid, "repeat")).status_code == 303
    draft = await client.get(url)
    cid = hidden(draft)["draft_cycle_id"]
    a, b = task_ids(draft)
    at("2026-04-15T14:00")
    assert (await start(client, url)).status_code == 303
    at("2026-04-15T14:20")
    assert (await reply(client, team, a)).status_code == 303
    at("2026-04-15T14:40")
    assert (await reply(client, team, b, "second")).status_code == 303
    at("2026-04-15T15:00")
    assert (
        await cycle_action(client, team, cid, "decide", decision="approve")
    ).status_code == 303
    assert await metrics(client, url) == (
        ["3", "5 ч", "2 ч 30 мин", "2 ч 30 мин"]
        if withdrawn
        else ["2", "5 ч", "2 ч", "3 ч"]
    )
    assert await report(client) == ["1 из 2", "0 из 0"]
    history = (await client.get(url)).text.split('<ol class="timeline">')[1]
    assert (
        history.count("У руководителя ·") == 1 and "У руководителя · 20 мин" in history
    )
    assert "Техническая проверка · 40 мин" in history
    assert "Техническая проверка · 1 ч" in history
    if withdrawn:
        await sign_as(client, team, "other")
        other, [task] = await ready(client)
        cid = close_data(await client.get(other))["cycle_id"]
        assert (await reply(client, team, task)).status_code == 303
        assert (
            await cycle_action(client, team, cid, "decide", decision="approve")
        ).status_code == 303
        assert await report(client) == ["1 из 3", "0 из 0"]
        await sign_as(client, team, "manager")
        assert await report(client) == ["1 из 2", "0 из 0"]
        assert (await client.get(other)).status_code == 404
        await sign_as(client, team, "other")
        assert await report(client) == ["0 из 1", "0 из 0"]
        assert "0 %" in (await client.get("/reports?month=2026-04")).text


async def test_k2_deadlines_and_late_next_month(client, team, at):
    at("2026-04-20T08:00")
    url, ids = await ready(client, (-4, -5, -6, -7), launch=False)
    assert (await upload(client, url, "spec", "ТЗ.pdf")).status_code == 303
    for i, limit in enumerate(["11:00", "10:00", "09:00", "10:30"]):
        assert (
            await assign(client, url, -4 - i, task=ids[i], due_at="2026-04-20T" + limit)
        ).status_code == 303
    assert (await start(client, url)).status_code == 303
    at("2026-04-20T10:00")
    for tid, who in zip(ids[:2], ["developer", "second"], strict=True):
        assert (await reply(client, team, tid, who)).status_code == 303
    assert (
        await reply(client, team, ids[2], "third", decision="return", text="Недочёт")
    ).status_code == 303
    await sign_as(client, team, "manager")
    assert await report(client) == ["1 из 1", "2 из 3"]
    next_url, [a, b] = await ready(client, (-4, -5))
    cid = close_data(await client.get(next_url))["cycle_id"]
    assert (await reply(client, team, a)).status_code == 303
    assert (await reply(client, team, b, "second")).status_code == 303
    assert (
        await cycle_action(client, team, cid, "decide", decision="approve")
    ).status_code == 303
    assert await report(client) == ["1 из 2", "2 из 3"]
    at("2026-05-01T10:00")
    assert (
        await reply(client, team, ids[3], "fourth", decision="return", text="Поздно")
    ).status_code == 303
    await sign_as(client, team, "head")
    assert await report(client) == ["1 из 2", "2 из 3"]
    assert await report(client, "2026-05") == ["0 из 0", "0 из 0"]
    history = (await client.get(url)).text.split('<ol class="timeline">')[1]
    assert history.count("Проверка завершена возвратом разработчика") == 1
    assert "20.04.2026 10:00" in history and "01.05.2026 10:00" in history


@pytest.mark.parametrize("stopped", [False, True])
async def test_effective_before_withdraw_or_stop(client, team, at, stopped):
    at("2026-04-10T09:00")
    url, ids = await ready(client, (-4, -5, -6), launch=False)
    for i, limit in enumerate(["09:30", "10:00", "15:00"]):
        assert (
            await assign(client, url, -4 - i, task=ids[i], due_at="2026-04-10T" + limit)
        ).status_code == 303
    assert (await start(client, url)).status_code == 303
    cid = close_data(await client.get(url))["cycle_id"]
    at("2026-04-10T10:00")
    assert (await reply(client, team, ids[0])).status_code == 303
    assert (await reply(client, team, ids[1], "second")).status_code == 303
    await sign_as(client, team, "manager")
    assert await report(client) == ["0 из 0", "0 из 0"]
    at("2026-04-10T11:00")
    if stopped:
        assert (await close(client, team, url)).status_code == 303
    else:
        assert (
            await cycle_action(client, team, cid, "withdraw", reason="Пересмотр")
        ).status_code == 303
    assert await metrics(client, url) == ["1"]
    assert await report(client) == ["0 из 0", "1 из 2"]
    at("2026-04-10T12:00")
    assert (
        await reply(client, team, ids[2], "third", text="Поздно")
    ).status_code == 303
    await sign_as(client, team, "manager")
    assert await report(client) == ["0 из 0", "1 из 2"]
    assert "Запоздалый ответ" in (await client.get(url)).text


async def test_exact_month_boundary(client, team, at):
    at("2026-04-30T23:00")
    url, [t] = await ready(client, launch=False)
    assert (
        await assign(client, url, task=t, due_at="2026-04-30T23:59")
    ).status_code == 303
    assert (await start(client, url)).status_code == 303
    cid = close_data(await client.get(url))["cycle_id"]
    at("2026-04-30T23:59")
    assert (await reply(client, team, t)).status_code == 303
    at("2026-05-01T00:00")
    assert (
        await cycle_action(client, team, cid, "decide", decision="approve")
    ).status_code == 303
    assert await report(client) == ["0 из 0", "0 из 0"]
    assert await report(client, "2026-05") == ["0 из 1", "1 из 1"]
    assert await metrics(client, url) == ["1", "1 ч", "1 ч", "0 с"]


async def test_attempts_only_after_start_and_retained_return(client, team, at):
    at("2026-04-01T08:00")
    empty = await create(client)
    assert await metrics(client, empty) == ["0"]
    assert (await close(client, team, empty)).status_code == 303
    assert await metrics(client, empty) == ["0"]
    url, _ = await ready(client, launch=False)
    assert await metrics(client, url) == ["0"]
    assert (await start(client, url)).status_code == 303
    assert await metrics(client, url) == ["1"]
    cid = close_data(await client.get(url))["cycle_id"]
    assert (
        await cycle_action(client, team, cid, "withdraw", reason="Пересмотр")
    ).status_code == 303
    assert await report(client) == ["0 из 0", "0 из 0"]
    assert (await client.get("/reports?month=2026-04")).text.count("Нет данных") == 2
    assert (await cycle_action(client, team, cid, "repeat")).status_code == 303
    page = await client.get(url)
    cid = hidden(page)["draft_cycle_id"]
    assert (await start(client, url)).status_code == 303
    assert (await reply(client, team, task_ids(page)[0])).status_code == 303
    assert (
        await cycle_action(
            client, team, cid, "decide", decision="return", resolution="Уточнить"
        )
    ).status_code == 303
    assert await report(client) == ["1 из 1", "0 из 0"]
    assert (await close(client, team, url)).status_code == 303
    assert await metrics(client, url) == ["2"]
    assert await report(client) == ["1 из 1", "0 из 0"]


async def test_report_access_and_parameters(client, team):
    url, [task] = await ready(client)
    assert (
        await reply(client, team, task, decision="return", text="Причина")
    ).status_code == 303
    assert (await client.get("/reports")).status_code == 403
    assert "/reports" not in (await client.get("/tasks")).text
    await sign_as(client, team, "manager")
    current = await client.get("/reports")
    assert local(now()).strftime("%Y-%m") in current.text and "1 из 1" in current.text
    await sign_as(client, team, "other")
    assert (await client.get(url)).status_code == 404
    assert "1 из 1" not in (await client.get("/reports")).text
    for query in [
        "project_id=" + url.split("/")[-1],
        "owner_id=-1",
        "month=2026-01&month=2026-01",
        "month=",
        "month=2026-00",
        "month=2026-1",
        "month=0001-01",
        "month=9999-12",
    ]:
        error = await client.get("/reports?" + query, headers={"accept": "text/html"})
        assert (
            error.status_code == 422
            and "1 из 1" not in error.text
            and "Проверка условий" not in error.text
        )
    client.cookies.clear()
    r = await client.get("/reports")
    assert r.status_code == 303 and r.headers["location"].endswith("/login")
