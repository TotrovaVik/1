from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, field_validator

from app.core.text import clean_text
from app.revisions.models import DocumentKind


class Document(BaseModel):
    id: int
    original_name: str
    document_kind: DocumentKind
    byte_size: int


class ObjectInfo(BaseModel):
    storage_key: UUID
    byte_size: int
    original_name: str
    sha256: bytes


class Note(BaseModel):
    model_config = ConfigDict(extra="forbid")
    form_id: UUID
    body: str

    @field_validator("body")
    @classmethod
    def validate_body(cls, value: str) -> str:
        if not (body := clean_text(value)):
            raise ValueError("Введите текст заметки")
        return body


class NoteView(BaseModel):
    id: int
    revision_number: int
    author: str
    created_at: datetime
    body: str
