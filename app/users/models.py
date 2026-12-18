from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    LargeBinary,
    String,
    Text,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class Role(StrEnum):
    HEAD = "head"
    MANAGER = "manager"
    DEVELOPER = "developer"


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("login <> '' AND login = lower(btrim(login))", name="login"),
        CheckConstraint("role IN ('head','manager','developer')", name="role"),
        CheckConstraint("role <> 'head' OR is_active", name="head_active"),
        CheckConstraint(
            "NOT is_active OR (password_hash IS NOT NULL AND btrim(password_hash) <> '')",
            name="credentials",
        ),
        CheckConstraint("NOT is_active OR btrim(name) <> ''", name="active_name"),
        Index(
            "uq_users_one_head",
            "role",
            unique=True,
            postgresql_where=text("role = 'head'"),
        ),
    )

    id: Mapped[int] = mapped_column(Identity(), primary_key=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    login: Mapped[str] = mapped_column(Text, unique=True)
    password_hash: Mapped[str | None] = mapped_column(Text)
    role: Mapped[str] = mapped_column(Text)
    is_active: Mapped[bool]


class UserSession(Base):
    __tablename__ = "user_sessions"
    __table_args__ = (CheckConstraint("octet_length(token_hash) = 32", name="digest"),)

    token_hash: Mapped[bytes] = mapped_column(LargeBinary, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
