from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from app.core.text import clean_text
from app.users.models import Role


class UserRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str


class Employee(UserRead):
    login: str
    role: Role
    is_active: bool


class Credentials(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    login: str = Field(min_length=1)
    password: SecretStr

    @field_validator("login", mode="before")
    @classmethod
    def normalize_login(cls, value: object) -> object:
        if isinstance(value, str):
            if "\x00" in value:
                raise ValueError("Недопустимый символ в логине")
            return value.strip().lower()
        return value

    @field_validator("password")
    @classmethod
    def validate_password(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().strip():
            raise ValueError("Введите пароль")
        return value


class NewAccount(Credentials):
    name: str = Field(min_length=1, max_length=100)

    @field_validator("name", mode="before")
    @classmethod
    def clean_name(cls, value: object) -> object:
        if isinstance(value, str):
            return clean_text(value)
        return value


class NewEmployee(NewAccount):
    role: Literal[Role.MANAGER, Role.DEVELOPER]
