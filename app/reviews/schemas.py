from datetime import datetime
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.text import clean_text
from app.reviews.models import CycleState, Decision
from app.revisions.schemas import Document


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Decision
    answer_text: str | None = None

    @field_validator("answer_text")
    @classmethod
    def normalize(cls, value: str | None) -> str | None:
        return clean_text(value)

    @model_validator(mode="after")
    def reason_required(self) -> Self:
        if self.decision == Decision.RETURN and not self.answer_text:
            raise ValueError("Укажите причину возврата")
        return self


class TaskStatus(BaseModel):
    id: int
    instruction: str | None
    due_at: datetime | None
    file_ids: list[int]
    decision: Decision | None
    answer_text: str | None
    answered_at: datetime | None
    revoked_at: datetime | None

    @property
    def effective(self) -> bool:
        return self.answered_at is not None and self.revoked_at is None

    @property
    def late(self) -> bool:
        return self.answered_at is not None and self.revoked_at is not None

    @property
    def status(self) -> str:
        if self.decision is not None:
            result = "Согласовано" if self.decision == Decision.AGREE else "Возврат"
            return f"Запоздалый ответ · {result}" if self.late else result
        return "Отозвано" if self.revoked_at is not None else "Ожидает ответа"

    def overdue(self, at: datetime) -> bool:
        return (
            self.due_at is not None
            and self.revoked_at is None
            and (self.answered_at or at) > self.due_at
        )


class AssignmentView(TaskStatus):
    developer_id: int
    developer_name: str
    active: bool
    missing: list[int]

    @property
    def developer_label(self) -> str:
        return f"{self.developer_name} · ID {self.developer_id}"


class Remark(BaseModel):
    cycle_number: int
    revision_number: int
    author: str
    answer_text: str
    answered_at: datetime
    late: bool
    decision: Decision

    @property
    def status(self) -> str:
        title = "Возврат" if self.decision == Decision.RETURN else "Пояснение"
        return f"Запоздалый ответ · {title}" if self.late else title


class IssuedTask(TaskStatus):
    remarks: list[Remark] = Field(default_factory=list)
    project_id: int
    project_name: str
    customer_name: str
    cycle_number: int
    revision_id: int
    revision_number: int
    started_at: datetime
    files: list[Document] = Field(default_factory=list)


class Reason(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str

    @field_validator("reason")
    @classmethod
    def valid_reason(cls, value: str) -> str:
        if not (body := clean_text(value)):
            raise ValueError("Укажите причину")
        return body


class CloseProject(Reason):
    cycle_id: int = Field(gt=0, le=2147483647)
    expected_state: CycleState
    draft_version: int | None = Field(default=None, gt=0, le=2147483647)


class HeadDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["approve", "return"]
    resolution: str | None = None

    @field_validator("resolution")
    @classmethod
    def normalize(cls, value: str | None) -> str | None:
        return clean_text(value)

    @model_validator(mode="after")
    def reason_required(self) -> Self:
        if self.decision == "return" and not self.resolution:
            raise ValueError("Укажите причину возврата")
        return self
