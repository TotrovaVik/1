from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.users.models import User, UserSession

REVISION = "b30e5cd8912a"


def migrate(connection: Connection, operation, revision: str) -> None:
    config = Config("alembic.ini")
    config.attributes["connection"] = connection
    operation(config, revision)


@pytest.mark.parametrize("legacy", [False, True])
async def test_accounts_upgrade(test_engine: AsyncEngine, legacy: bool):
    # Даже DDL живёт только до rollback внешней транзакции.
    async with test_engine.connect() as conn:
        schema = "accounts_" + uuid4().hex
        await conn.execute(text(f"CREATE SCHEMA {schema}"))
        await conn.execute(text(f"SET LOCAL search_path TO {schema}"))
        if legacy:
            await conn.run_sync(migrate, command.upgrade, "71d941812b6e")
            await conn.execute(
                text("INSERT INTO users(name) VALUES ('Тёзка'), ('Тёзка')")
            )
        for _ in range(2):
            await conn.run_sync(migrate, command.upgrade, REVISION)
            rows = await conn.execute(
                text(
                    "SELECT id,name,login,password_hash,role,is_active FROM users ORDER BY id"
                )
            )
            expected = [
                (i, "Тёзка", f"legacy.{i}", None, "developer", False) for i in (1, 2)
            ]
            assert rows.all() == (expected if legacy else [])
        columns = await conn.execute(
            text("""
            SELECT table_name, column_name, data_type, is_nullable
            FROM information_schema.columns WHERE table_schema=current_schema()
            AND table_name IN ('users','user_sessions')""")
        )
        assert set(columns) == {
            ("users", "id", "integer", "NO"),
            ("users", "name", "character varying", "NO"),
            ("users", "login", "text", "NO"),
            ("users", "password_hash", "text", "YES"),
            ("users", "role", "text", "NO"),
            ("users", "is_active", "boolean", "NO"),
            ("user_sessions", "token_hash", "bytea", "NO"),
            ("user_sessions", "user_id", "integer", "NO"),
            ("user_sessions", "expires_at", "timestamp with time zone", "NO"),
        }
        indexes = dict(
            (
                await conn.execute(
                    text(
                        "SELECT indexname,indexdef FROM pg_indexes WHERE schemaname=current_schema()"
                    )
                )
            ).all()
        )
        assert "UNIQUE INDEX" in indexes["uq_users_login"]
        assert "UNIQUE INDEX" in indexes["uq_users_one_head"]
        assert "WHERE (role = 'head'::text)" in indexes["uq_users_one_head"]
        assert "(user_id)" in indexes["ix_user_sessions_user_id"]
        assert (
            await conn.scalar(
                text("""SELECT pg_get_constraintdef(oid) FROM pg_constraint
            WHERE conrelid='user_sessions'::regclass AND contype='f'""")
            )
            == "FOREIGN KEY (user_id) REFERENCES users(id)"
        )
        await conn.run_sync(migrate, command.downgrade, "71d941812b6e")
        assert await conn.scalar(text("SELECT to_regclass('user_sessions')")) is None
        assert (await conn.execute(text("SELECT * FROM users ORDER BY id"))).all() == (
            [(1, "Тёзка"), (2, "Тёзка")] if legacy else []
        )


async def test_upgrade_refuses_unexpected_users(test_engine: AsyncEngine):
    async with test_engine.connect() as conn:
        schema = "accounts_" + uuid4().hex
        await conn.execute(text(f"CREATE SCHEMA {schema}"))
        await conn.execute(text(f"SET LOCAL search_path TO {schema}"))
        await conn.run_sync(migrate, command.upgrade, "71d941812b6e")
        await conn.execute(text("ALTER TABLE users ADD COLUMN role text"))
        with pytest.raises(DBAPIError, match="Expected the original"):
            await conn.run_sync(migrate, command.upgrade, REVISION)


async def test_account_constraints(
    test_session_factory: async_sessionmaker[AsyncSession],
):
    async with test_session_factory.begin() as session:
        valid = dict(
            name="Имя",
            login="user",
            password_hash="hash",
            role="developer",
            is_active=True,
        )
        head = User(**(valid | dict(login="head", role="head")))
        session.add(head)
        await session.flush()
        for changes, code, name in [
            (dict(login=" User "), "23514", "ck_users_login"),
            (dict(login="head"), "23505", "uq_users_login"),
            (dict(role="guest"), "23514", "ck_users_role"),
            (dict(role="head"), "23505", "uq_users_one_head"),
            (dict(role="head", is_active=False), "23514", "ck_users_head_active"),
            (dict(password_hash=None), "23514", "ck_users_credentials"),
            (dict(password_hash=" "), "23514", "ck_users_credentials"),
            (dict(name=" "), "23514", "ck_users_active_name"),
        ]:
            with pytest.raises(IntegrityError) as err:
                async with session.begin_nested():
                    session.add(User(**(valid | changes)))
            assert err.value.orig.sqlstate == code
            assert err.value.orig.__cause__.constraint_name == name
        for size, uid, code, name in [
            (31, head.id, "23514", "ck_user_sessions_digest"),
            (33, head.id, "23514", "ck_user_sessions_digest"),
            (32, -1, "23503", "fk_user_sessions_user_id_users"),
        ]:
            with pytest.raises(IntegrityError) as err:
                async with session.begin_nested():
                    session.add(
                        UserSession(
                            token_hash=bytes(size),
                            user_id=uid,
                            expires_at=text("now()"),
                        )
                    )
            assert err.value.orig.sqlstate == code
            assert err.value.orig.__cause__.constraint_name == name


@pytest.mark.parametrize("legacy", [False, True])
async def test_project_upgrade(test_engine: AsyncEngine, legacy: bool):
    async with test_engine.connect() as conn:
        schema = "projects_" + uuid4().hex
        await conn.execute(text(f"CREATE SCHEMA {schema}"))
        await conn.execute(text(f"SET LOCAL search_path TO {schema}"))
        if legacy:
            await conn.run_sync(migrate, command.upgrade, "71d941812b6e")
            await conn.execute(
                text("INSERT INTO users(name) VALUES ('Тёзка'), ('Тёзка')")
            )
            await conn.run_sync(migrate, command.upgrade, REVISION)
        for _ in range(2):
            await conn.run_sync(migrate, command.upgrade, "8e799756edfc")
            rows = await conn.execute(
                text("SELECT id,name,login,is_active FROM users ORDER BY id")
            )
            assert rows.all() == (
                [(1, "Тёзка", "legacy.1", False), (2, "Тёзка", "legacy.2", False)]
                if legacy
                else []
            )
        columns = await conn.execute(
            text("""
            SELECT table_name, array_agg(column_name::text ORDER BY ordinal_position)
            FROM information_schema.columns WHERE table_schema=current_schema()
            AND table_name IN ('projects','revisions','review_cycles') GROUP BY table_name
        """)
        )
        assert dict(columns.all()) == {
            "projects": "id owner_id form_id name customer_name predecessor_id draft_version closed_by_id closed_at close_reason".split(),
            "revisions": "id project_id number fixed_at".split(),
            "review_cycles": "id project_id revision_id number state started_at submitted_at finished_at actor_id resolution".split(),
        }
        indexes = dict(
            (
                await conn.execute(
                    text(
                        "SELECT indexname,indexdef FROM pg_indexes WHERE schemaname=current_schema()"
                    )
                )
            ).all()
        )
        assert "NULLS NOT DISTINCT" in indexes["uq_revisions_project_id_number"]
        assert "WHERE (finished_at IS NULL)" in indexes["uq_review_cycles_open"]
        assert (
            "WHERE (state = 'approved'::text)" in indexes["uq_review_cycles_approved"]
        )
        assert (
            "WHERE (finished_at IS NOT NULL)" in indexes["ix_review_cycles_finished_at"]
        )
        fk = await conn.scalar(
            text("""SELECT pg_get_constraintdef(oid) FROM pg_constraint
            WHERE conrelid='review_cycles'::regclass AND conname='fk_review_cycles_project_id_revision_id_revisions'""")
        )
        assert (
            fk
            == "FOREIGN KEY (project_id, revision_id) REFERENCES revisions(project_id, id)"
        )
        await conn.run_sync(migrate, command.downgrade, REVISION)
        for table in ("projects", "revisions", "review_cycles"):
            assert (
                await conn.scalar(text("SELECT to_regclass(:name)"), {"name": table})
                is None
            )


async def upgrade_feature(conn, legacy: bool, previous: str, current: str):
    schema = "feature_" + uuid4().hex
    await conn.execute(text(f"CREATE SCHEMA {schema}"))
    await conn.execute(text(f"SET LOCAL search_path TO {schema}"))
    if legacy:
        await conn.run_sync(migrate, command.upgrade, "71d941812b6e")
        await conn.execute(text("INSERT INTO users(name) VALUES ('Тёзка'), ('Тёзка')"))
        await conn.run_sync(migrate, command.upgrade, previous)
    for _ in range(2):
        await conn.run_sync(migrate, command.upgrade, current)
        assert (
            await conn.execute(text("SELECT id,name,is_active FROM users ORDER BY id"))
        ).all() == ([(1, "Тёзка", False), (2, "Тёзка", False)] if legacy else [])


@pytest.mark.parametrize("legacy", [False, True])
async def test_documents_upgrade(test_engine: AsyncEngine, legacy: bool):
    async with test_engine.connect() as conn:
        await upgrade_feature(conn, legacy, "8e799756edfc", "797e8abcc9ef")
        columns = await conn.execute(
            text(
                """SELECT table_name, array_agg(column_name::text ORDER BY ordinal_position) FROM information_schema.columns WHERE table_schema=current_schema() AND table_name IN ('files','revision_files') AND is_nullable='NO' GROUP BY table_name"""
            )
        )
        assert dict(columns.all()) == {
            "files": "id storage_key original_name byte_size sha256".split(),
            "revision_files": "revision_id file_id document_kind".split(),
        }
        assert "WHERE (document_kind = 'contract'::text)" in await conn.scalar(
            text(
                "SELECT indexdef FROM pg_indexes WHERE schemaname=current_schema() AND indexname='uq_revision_files_contract'"
            )
        )
        assert (
            await conn.scalars(
                text(
                    "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid='revision_files'::regclass AND contype='f' ORDER BY conname"
                )
            )
        ).all() == [
            "FOREIGN KEY (file_id) REFERENCES files(id)",
            "FOREIGN KEY (revision_id) REFERENCES revisions(id)",
        ]
        await conn.run_sync(migrate, command.downgrade, "8e799756edfc")
        assert await conn.scalar(
            text(
                "SELECT to_regclass('files') IS NULL AND to_regclass('revision_files') IS NULL"
            )
        )


@pytest.mark.parametrize("legacy", [False, True])
async def test_tasks_upgrade(test_engine: AsyncEngine, legacy: bool):
    async with test_engine.connect() as conn:
        await upgrade_feature(conn, legacy, "797e8abcc9ef", "8bee288881e5")
        columns = await conn.execute(
            text(
                """SELECT table_name, array_agg(column_name::text ORDER BY ordinal_position) FROM information_schema.columns WHERE table_schema=current_schema() AND table_name IN ('review_tasks','task_files') GROUP BY table_name"""
            )
        )
        assert dict(columns.all()) == {
            "review_tasks": "id cycle_id developer_id instruction due_at revoked_at decision answer_text answered_at".split(),
            "task_files": "task_id file_id".split(),
        }
        indexes = dict(
            (
                await conn.execute(
                    text(
                        "SELECT indexname,indexdef FROM pg_indexes WHERE schemaname=current_schema()"
                    )
                )
            ).all()
        )
        assert "AND (revoked_at IS NULL)" in indexes["uq_review_tasks_effective_return"]
        assert (
            "(cycle_id, developer_id)"
            in indexes["uq_review_tasks_cycle_id_developer_id"]
        )
        assert (
            "(developer_id, cycle_id)"
            in indexes["ix_review_tasks_developer_id_cycle_id"]
        )
        assert set(
            await conn.scalars(
                text(
                    "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid IN ('review_tasks'::regclass,'task_files'::regclass) AND contype='f'"
                )
            )
        ) == {
            "FOREIGN KEY (cycle_id) REFERENCES review_cycles(id)",
            "FOREIGN KEY (developer_id) REFERENCES users(id)",
            "FOREIGN KEY (file_id) REFERENCES files(id)",
            "FOREIGN KEY (task_id) REFERENCES review_tasks(id)",
        }
        await conn.run_sync(migrate, command.downgrade, "797e8abcc9ef")
        assert await conn.scalar(
            text(
                "SELECT to_regclass('review_tasks') IS NULL AND to_regclass('task_files') IS NULL"
            )
        )


@pytest.mark.parametrize("legacy", [False, True])
async def test_notes_upgrade(test_engine: AsyncEngine, legacy: bool):
    async with test_engine.connect() as conn:
        await upgrade_feature(conn, legacy, "8bee288881e5", "e1c1f4957a55")
        columns = await conn.execute(
            text("""
            SELECT table_name, column_name, data_type, is_nullable
            FROM information_schema.columns WHERE table_schema=current_schema()
            AND table_name <> 'alembic_version' ORDER BY table_name, ordinal_position
        """)
        )
        rows = columns.all()
        assert len(rows) == 58 and len({row.table_name for row in rows}) == 10
        assert [
            (r.column_name, r.data_type, r.is_nullable)
            for r in rows
            if r.table_name == "revision_notes"
        ] == [
            ("id", "integer", "NO"),
            ("revision_id", "integer", "NO"),
            ("author_id", "integer", "NO"),
            ("form_id", "uuid", "NO"),
            ("body", "text", "NO"),
            ("created_at", "timestamp with time zone", "NO"),
        ]
        indexes = dict(
            (
                await conn.execute(
                    text("""
            SELECT indexname,indexdef FROM pg_indexes WHERE schemaname=current_schema()
            AND tablename='revision_notes'
        """)
                )
            ).all()
        )
        assert (
            "(revision_id, created_at)"
            in indexes["ix_revision_notes_revision_id_created_at"]
        )
        assert "(author_id, form_id)" in indexes["uq_revision_notes_author_id_form_id"]
        assert set(
            await conn.scalars(
                text("""
            SELECT pg_get_constraintdef(oid) FROM pg_constraint
            WHERE conrelid='revision_notes'::regclass AND contype='f'
        """)
            )
        ) == {
            "FOREIGN KEY (revision_id) REFERENCES revisions(id)",
            "FOREIGN KEY (author_id) REFERENCES users(id)",
        }
        await conn.run_sync(migrate, command.downgrade, "8bee288881e5")
        assert await conn.scalar(text("SELECT to_regclass('revision_notes') IS NULL"))
