"""Служебные функции для работы с реальными формами приложения в тестах."""

import re
from io import BytesIO

from httpx import AsyncClient, Response
from pypdf import PdfWriter


def hidden(response: Response) -> dict[str, str]:
    return dict(
        re.findall(r'type="hidden" name="([^"]+)" value="([^"]+)"', response.text)
    )


async def create(client: AsyncClient, **fields: str) -> str:
    data = hidden(await client.get("/projects"))
    response = await client.post("/projects", data=data | fields)
    assert response.status_code == 303
    return response.headers["location"]


def pdf(label="test", size=None):
    stream = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(80, 100)
    writer.add_metadata({"/Title": label})
    writer.write(stream)
    data = stream.getvalue()
    if size:
        # Сохраняем смещения объектов и xref, увеличиваем комментарий перед startxref.
        offset = data.index(b"startxref")
        data = (
            data[:offset] + b"%" + b" " * (size - len(data) - 2) + b"\n" + data[offset:]
        )
        assert len(data) == size
    return data


async def upload(
    client: AsyncClient,
    url: str,
    kind="contract",
    name="Договор.pdf",
    content=None,
    *,
    replace=None,
    data=None,
):
    if data is None:
        data = draft_data(await client.get(url))
    target = url + "/draft/files"
    if replace is not None:
        target += f"/{replace}/replace"
    return await client.post(
        target,
        data=data | dict(document_kind=kind),
        files={"file": (name, pdf() if content is None else content, "text/plain")},
    )


def documents(page: Response):
    # Отделяем полный текущий комплект от ссылок в поручениях и истории.
    bundle = re.search(r'<section [^>]*id="bundle".*?</section>', page.text, re.S)
    html = bundle.group() if bundle else page.text
    return [
        (int(r), int(f)) for r, f in re.findall(r"/revisions/(\d+)/files/(\d+)", html)
    ]


def download_url(revision_id: int, file_id: int):
    return f"/revisions/{revision_id}/files/{file_id}"


def draft_data(page):
    return {
        k: v
        for k, v in hidden(page).items()
        if k in {"draft_version", "draft_cycle_id", "csrf"}
    }


async def assign(client, url, dev=-4, *, task=None, data=None, **fields):
    if data is None:
        data = draft_data(await client.get(url))
    target = url + "/draft/tasks" + (f"/{task}" if task is not None else "")
    return await client.post(target, data=data | dict(developer_id=dev) | fields)


def task_ids(page):
    return [
        int(value) for value in re.findall(r'data-dialog="assign-(\d+)"', page.text)
    ]


async def start(client, url, data=None):
    if data is None:
        data = draft_data(await client.get(url))
    return await client.post(url + "/draft/start", data=data)


async def ready(client, developers=(-4,), *, launch=True):
    url = await create(client, name="Проверка условий", customer_name="Клиент")
    assert (await upload(client, url)).status_code == 303
    for developer in developers:
        assert (
            await assign(client, url, developer, instruction=f"Поручение {developer}")
        ).status_code == 303
    page = await client.get(url)
    ids = task_ids(page)
    assert len(ids) == len(developers)
    if launch:
        assert (await start(client, url, draft_data(page))).status_code == 303
    return url, ids


async def sign_as(client, team, who):
    client.cookies.set("session", team[who])
    return hidden(await client.get("/", follow_redirects=True))["csrf"]


async def reply(
    client, team, task, who="developer", decision="agree", text="", **extra
):
    csrf = await sign_as(client, team, who)
    return await client.post(
        f"/tasks/{task}/answer",
        data=dict(csrf=csrf, decision=decision, answer_text=text) | extra,
    )


async def disable(client, team, employee_id):
    csrf = await sign_as(client, team, "head")
    response = await client.post(f"/users/{employee_id}/disable", data=dict(csrf=csrf))
    assert response.status_code == 303


def close_data(page):
    return {
        k: v
        for k, v in hidden(page).items()
        if k in {"cycle_id", "expected_state", "draft_version", "csrf"}
    }


async def cycle_action(client, team, cycle_id, action, *, who=None, **fields):
    csrf = await sign_as(
        client, team, who or ("head" if action == "decide" else "manager")
    )
    return await client.post(
        f"/cycles/{cycle_id}/{action}", data={"csrf": csrf} | fields
    )


async def close(
    client, team, url, reason="Работа прекращена", *, who="manager", data=None
):
    token = await sign_as(client, team, who)
    if data is None:
        data = close_data(await client.get(url))
    return await client.post(
        url + "/close", data=data | dict(reason=reason, csrf=token)
    )


def note_data(page, body):
    fields = hidden(page)
    return dict(csrf=fields["csrf"], form_id=fields["form_id"], body=body)
