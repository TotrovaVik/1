"""Учётные записи и сеансы сотрудников."""

import sqlalchemy as sa
from alembic import op

revision = "b30e5cd8912a"
down_revision = "71d941812b6e"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Не присваивать служебные логины записям из другой версии приложения.
    op.execute("""
        DO $$ BEGIN
            IF (SELECT array_agg(attname::text ORDER BY attname)
                FROM pg_attribute WHERE attrelid = 'users'::regclass
                AND attnum > 0 AND NOT attisdropped) IS DISTINCT FROM ARRAY['id','name']
            THEN RAISE EXCEPTION 'Expected the original users(id, name) table';
            END IF;
        END $$;
    """)
    op.add_column("users", sa.Column("login", sa.Text()))
    op.add_column("users", sa.Column("password_hash", sa.Text()))
    op.add_column("users", sa.Column("role", sa.Text()))
    op.add_column("users", sa.Column("is_active", sa.Boolean()))
    op.execute("""
        UPDATE users SET login = 'legacy.' || id::text,
            role = 'developer', is_active = false
    """)
    for column in ("login", "role", "is_active"):
        op.alter_column("users", column, nullable=False)
    op.create_unique_constraint("uq_users_login", "users", ["login"])
    op.create_check_constraint(
        "login", "users", "login <> '' AND login = lower(btrim(login))"
    )
    op.create_check_constraint(
        "role", "users", "role IN ('head','manager','developer')"
    )
    op.create_check_constraint("head_active", "users", "role <> 'head' OR is_active")
    op.create_check_constraint(
        "credentials",
        "users",
        "NOT is_active OR (password_hash IS NOT NULL AND btrim(password_hash) <> '')",
    )
    op.create_check_constraint(
        "active_name", "users", "NOT is_active OR btrim(name) <> ''"
    )
    op.create_index(
        "uq_users_one_head",
        "users",
        ["role"],
        unique=True,
        postgresql_where=sa.text("role = 'head'"),
    )
    op.create_table(
        "user_sessions",
        sa.Column("token_hash", sa.LargeBinary(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("octet_length(token_hash) = 32", name="digest"),
    )
    op.create_index("ix_user_sessions_user_id", "user_sessions", ["user_id"])


def downgrade() -> None:
    op.drop_table("user_sessions")
    op.drop_index("uq_users_one_head", table_name="users")
    for name in ("active_name", "credentials", "head_active", "role", "login"):
        op.drop_constraint(op.f("ck_users_" + name), "users", type_="check")
    op.drop_constraint("uq_users_login", "users", type_="unique")
    for column in ("is_active", "role", "password_hash", "login"):
        op.drop_column("users", column)
