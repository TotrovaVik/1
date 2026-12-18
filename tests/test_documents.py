import hashlib
from datetime import UTC, datetime
from io import BytesIO
from urllib.parse import unquote
from uuid import uuid4
from zipfile import ZipFile

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.core.errors import StorageUnavailable
from app.projects.models import Project
from app.reviews.models import ReviewCycle
from app.revisions.models import File, Revision, RevisionFile
from app.revisions.repository import RevisionRepository
from tests.helpers import (
    create,
    documents,
    download_url,
    draft_data,
    hidden,
    pdf,
    upload,
)

LIMIT = 20 * 1024 * 1024


def docx(size=None, bad_xml=False):
    data = BytesIO()
    with ZipFile(data, mode="w") as archive:
        archive.writestr(
            "[Content_Types].xml",
            """<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
        <Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>""",
        )
        archive.writestr(
            "_rels/.rels",
            """<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
        <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>""",
        )
        archive.writestr(
            "word/document.xml",
            "broken"
            if bad_xml
            else """<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p/></w:body></w:document>""",
        )
        archive.writestr("word/media/test.bin", b"")
    if size:
        padding = size - len(data.getvalue())
        new = BytesIO()
        with ZipFile(data) as source, ZipFile(new, mode="w") as target:
            for name in source.namelist():
                target.writestr(name, source.read(name) or b"x" * padding)
        assert len(new.getvalue()) == size
        return new.getvalue()
    return data.getvalue()


async def versions(factory):
    async with factory() as s:
        return (
            await s.scalar(select(Project.draft_version)),
            await s.scalar(select(func.count()).select_from(File)),
            await s.scalar(select(func.count()).select_from(RevisionFile)),
        )


async def test_documents_and_versions(client, team, store, test_session_factory):
    url = await create(client)
    old = draft_data(await client.get(url))
    name = "ТЗ версия 1.PDF"
    contents = [pdf("a"), pdf("b"), pdf("a")]
    for index, data in enumerate(contents, 1):
        assert (await upload(client, url, "spec", name, data)).status_code == 303
        assert await versions(test_session_factory) == (1 + index, index, index)
    stale = await upload(client, url, data=old)
    assert (
        stale.status_code == 409
        and name in stale.text
        and hidden(stale)["draft_version"] == "4"
    )
    assert (
        await client.post(url + "/draft", data=old | {"name": "нет"})
    ).status_code == 409
    assert len(list(store.iterdir())) == 3
    page = await client.get(url)
    files = documents(page)
    assert len(files) == 3 and len(set(files)) == 3
    async with test_session_factory() as s:
        rows = (await s.scalars(select(File).order_by(File.id))).all()
    assert len({r.storage_key for r in rows}) == 3
    for pair, row, content in zip(files, rows, contents, strict=True):
        response = await client.get(download_url(*pair))
        assert response.status_code == 200 and response.content == content
        assert (
            unquote(response.headers["content-disposition"])
            == "attachment; filename*=UTF-8''" + name
        )
        assert "no-store" in response.headers["cache-control"]
        assert row.sha256 == hashlib.sha256(content).digest() and row.byte_size == len(
            content
        )
        assert str(row.storage_key) not in page.text and str(store) not in page.text
        assert (store / str(row.storage_key)).read_bytes() == content
    assert (await upload(client, url)).status_code == 303
    assert (await upload(client, url)).status_code == 409
    assert await versions(test_session_factory) == (5, 4, 4)


async def test_replacement_and_rollback(
    client, team, store, test_session_factory, monkeypatch
):
    url = await create(client)
    assert (await upload(client, url, content=pdf("first"))).status_code == 303
    [old] = documents(await client.get(url))
    [original] = store.iterdir()

    async def broken(self, revision_id, file_id, kind):
        assert await self._session.get(RevisionFile, old) is None
        assert len(list(store.glob("*.part"))) == 1
        raise StorageUnavailable

    with monkeypatch.context() as change:
        change.setattr(RevisionRepository, "attach", broken)
        failed = await upload(client, url, replace=old[1])
    assert failed.status_code == 503 and str(store) not in failed.text
    assert list(store.iterdir()) == [original] and (
        await client.get(download_url(*old))
    ).content == pdf("first")
    assert await versions(test_session_factory) == (2, 1, 1)
    assert (
        await upload(client, url, replace=old[1], content=pdf("second"))
    ).status_code == 303
    assert await versions(test_session_factory) == (3, 2, 1)
    [new] = documents(await client.get(url))
    assert new[1] != old[1] and (await client.get(download_url(*new))).content == pdf(
        "second"
    )
    assert (await client.get(download_url(*old))).status_code == 404
    assert original.read_bytes() == pdf("first")
    data = draft_data(await client.get(url))
    assert (
        await client.post(f"{url}/draft/files/{new[1]}/remove", data=data)
    ).status_code == 303
    assert (await client.get(download_url(*new))).status_code == 404
    assert len(list(store.iterdir())) == 2 and await versions(test_session_factory) == (
        4,
        2,
        0,
    )


@pytest.mark.parametrize(("extension", "factory"), [("pDf", pdf), ("docx", docx)])
async def test_boundary_files(
    client, team, store, test_session_factory, extension, factory
):
    url = await create(client)
    name = "Файл." + extension
    body = factory(size=LIMIT)
    assert (await upload(client, url, name=name, content=body)).status_code == 303
    assert (await upload(client, url, "other", name, body + b"x")).status_code == 413
    [item] = store.iterdir()
    assert item.stat().st_size == LIMIT
    assert await versions(test_session_factory) == (2, 1, 1)


async def test_invalid_uploads(client, team, store, test_session_factory, monkeypatch):
    from app.core.config import settings

    url = await create(client)
    good = pdf()
    for name in (
        "../bad.pdf",
        "C:\\bad.pdf",
        "a\n.pdf",
        "a\x01.pdf",
        "a\u202e.pdf",
        "a.exe",
        "空" * 90 + ".pdf",
    ):
        assert (await upload(client, url, name=name, content=good)).status_code == 422
    for bad in (b"", b"\x00", good[:-9], b"%PDF-1.4\n%%EOF", docx()):
        assert (await upload(client, url, content=bad)).status_code == 422
    for bad in (b"PK\x03\x04", docx()[:-9], docx(bad_xml=True), good):
        assert (
            await upload(client, url, name="a.docx", content=bad)
        ).status_code == 422
    assert (await upload(client, url, kind="unknown")).status_code == 422
    data = draft_data(await client.get(url))
    endpoint = url + "/draft/files"
    assert (
        await client.post(endpoint, data=data, files=[("file", ("a.pdf", good))] * 2)
    ).status_code == 422
    assert (await upload(client, url, data=data | dict(file_id="1"))).status_code == 422
    assert (await upload(client, url, data=data | dict(csrf="нет"))).status_code == 403
    no_key = data.copy()
    del no_key["csrf"]
    assert (await upload(client, url, data=no_key)).status_code == 403
    monkeypatch.setattr(settings, "docx_unpacked_limit", 16)
    assert (await upload(client, url, name="a.docx", content=docx())).status_code == 422
    assert await versions(test_session_factory) == (1, 0, 0) and not list(
        store.iterdir()
    )


async def test_upload_interrupt_and_stream_limit(
    client, team, store, test_session_factory, monkeypatch
):
    from app.core.config import settings
    from app.files import storage

    url = await create(client)
    endpoint = url + "/draft/files"
    data = draft_data(await client.get(url)) | dict(document_kind="contract")
    request = httpx.Request(
        "POST", endpoint, data=data, files={"file": ("a.pdf", pdf())}
    )
    raw = request.read()

    async def send(chunks):
        async def content():
            for chunk in chunks:
                yield chunk

        return await client.post(
            endpoint,
            content=content(),
            headers={"Content-Type": request.headers["content-type"]},
        )

    assert (await send([raw[:-12]])).status_code == 422
    with monkeypatch.context() as change:
        change.setattr(settings, "upload_limit", len(pdf()) - 1)
        assert (await send([raw[:100], raw[100:]])).status_code == 413
        change.setattr(settings, "multipart_overhead", 100)
        assert (await send([raw])).status_code == 413

    class Interrupted:
        calls = 0

        def read(self, n):
            self.calls += 1
            if self.calls == 1:
                return b"start"
            raise OSError("read")

    with pytest.raises(StorageUnavailable):
        async with storage.stage(Interrupted(), "a.pdf"):
            pytest.fail("partial file accepted")

    def no_space(*args):
        raise OSError(28, "Disk full", str(store))

    with monkeypatch.context() as change:
        change.setattr(storage.os, "link", no_space)
        response = await upload(client, url)
        assert response.status_code == 503 and str(store) not in response.text
    assert await versions(test_session_factory) == (1, 0, 0) and not list(
        store.iterdir()
    )


async def test_document_access_and_missing_bytes(
    client, team, store, test_session_factory, monkeypatch
):
    from app.files import storage

    url = await create(client)
    assert (await upload(client, url)).status_code == 303
    [pair] = documents(await client.get(url))
    path = download_url(*pair)
    [item] = store.iterdir()
    for who, expected in [("head", 200), ("developer", 404), ("other", 404)]:
        client.cookies.set("session", team[who])
        resp = await client.get(path)
        assert resp.status_code == expected and (resp.content == pdf()) == (
            expected == 200
        )
        csrf = hidden(await client.get("/", follow_redirects=True))["csrf"]
        assert (await upload(client, url, data=dict(csrf=csrf))).status_code == (
            403 if who == "head" else 404
        )
        assert (await client.get(f"/static/{item.name}")).status_code == 404
    other = await create(client)
    bad = draft_data(await client.get(other))
    assert (await upload(client, other, replace=pair[1])).status_code == 404
    assert (
        await upload(client, other, data=bad | dict(file_id=str(pair[1])))
    ).status_code == 422
    assert (
        await client.post(f"{other}/draft/files/{pair[1]}/remove", data=bad)
    ).status_code == 404
    assert (await upload(client, other)).status_code == 303
    [foreign] = documents(await client.get(other))
    assert (await client.get(download_url(foreign[0], pair[1]))).status_code == 404
    client.cookies.set("session", team["manager"])
    item.unlink()
    with monkeypatch.context() as change:
        change.setattr(
            storage, "open_object", lambda *a: pytest.fail("list opened bytes")
        )
        assert documents(await client.get(url)) == [pair]
    missing = await client.get(path)
    assert (
        missing.status_code == 503
        and str(store) not in missing.text
        and item.name not in missing.text
    )
    assert await versions(test_session_factory) == (2, 2, 2)


async def test_historical_pair_survives_removal(
    client, team, store, test_session_factory
):
    url = await create(client)
    assert (await upload(client, url)).status_code == 303
    [pair] = documents(await client.get(url))
    now = datetime.now(UTC)
    async with test_session_factory.begin() as s:
        cycle = await s.scalar(select(ReviewCycle))
        revision = await s.get(Revision, cycle.revision_id)
        cycle.number = revision.number = 1
        cycle.started_at = cycle.finished_at = revision.fixed_at = now
        cycle.state = "withdrawn"
        cycle.actor_id = -1
        cycle.resolution = "Причина"
        await s.flush()
        draft = Revision(project_id=cycle.project_id)
        s.add(draft)
        await s.flush()
        s.add(
            ReviewCycle(
                project_id=cycle.project_id, revision_id=draft.id, state="draft"
            )
        )
        s.add(
            RevisionFile(
                revision_id=draft.id, file_id=pair[1], document_kind="contract"
            )
        )
    data = draft_data(await client.get(url))
    assert (
        await client.post(f"{url}/draft/files/{pair[1]}/remove", data=data)
    ).status_code == 303
    assert (await client.get(download_url(draft.id, pair[1]))).status_code == 404
    assert (await client.get(download_url(*pair))).content == pdf()
    assert await versions(test_session_factory) == (3, 1, 1)


async def test_document_constraints(client, team, test_session_factory):
    url = await create(client)
    assert (await upload(client, url)).status_code == 303
    [pair] = documents(await client.get(url))
    async with test_session_factory.begin() as s:
        record = await s.get(File, pair[1])
        fields = dict(
            storage_key=uuid4(), original_name="a.pdf", byte_size=1, sha256=bytes(32)
        )
        second = File(**fields)
        s.add(second)
        await s.flush()
        link = dict(revision_id=pair[0], file_id=second.id, document_kind="contract")
        for obj, code, constraint in [
            (
                File(**(fields | dict(storage_key=record.storage_key))),
                "23505",
                "uq_files_storage_key",
            ),
            (File(**(fields | dict(original_name=" "))), "23514", "ck_files_name"),
            (File(**(fields | dict(byte_size=0))), "23514", "ck_files_size"),
            (File(**(fields | dict(sha256=b""))), "23514", "ck_files_digest"),
            (RevisionFile(**link), "23505", "uq_revision_files_contract"),
            (
                RevisionFile(**(link | dict(document_kind="invalid"))),
                "23514",
                "ck_revision_files_kind",
            ),
            (
                RevisionFile(**(link | dict(document_kind="spec", file_id=-1))),
                "23503",
                "fk_revision_files_file_id_files",
            ),
        ]:
            with pytest.raises(IntegrityError) as err:
                async with s.begin_nested():
                    s.add(obj)
            assert (
                err.value.orig.sqlstate,
                err.value.orig.__cause__.constraint_name,
            ) == (code, constraint)
