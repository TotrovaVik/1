import re
from datetime import datetime
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.text import clean_text
from app.core.time import deadline
from app.reviews.models import CycleState
from app.reviews.schemas import AssignmentView
from app.revisions.models import DocumentKind
from app.revisions.schemas import Document
from app.users.models import Role
from app.users.schemas import Employee


class Details(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = None
    customer_name: str | None = None

    @field_validator("name", "customer_name")
    @classmethod
    def clean(cls, value: str | None) -> str | None:
        return clean_text(value)


class CreateProject(Details):
    form_id: UUID


class DraftAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    draft_cycle_id: int = Field(gt=0, le=2147483647)
    draft_version: int = Field(gt=0, le=2147483647)


class EditDraft(Details, DraftAction):
    pass


class AttachDocument(DraftAction):
    document_kind: DocumentKind


class Assignment(DraftAction):
    developer_id: int = Field(ge=-2147483648, le=2147483647)
    instruction: str | None = None
    due_at: datetime | None = None
    selection: Literal["all", "selected"] | None = None
    file_ids: list[int] = Field(default_factory=list)

    @field_validator("instruction")
    @classmethod
    def normalize(cls, value: str | None) -> str | None:
        return clean_text(value)

    @field_validator("due_at", mode="before")
    @classmethod
    def parse_due(cls, value: object) -> datetime | None:
        if value is None or value == "":
            return None
        if isinstance(value, str) and re.fullmatch(
            r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d{1,6})?)?(Z|[+-]\d{2}:\d{2})?",
            value,
        ):
            value = datetime.fromisoformat(value)
        if not isinstance(value, datetime):
            raise ValueError("Некорректный срок")
        return deadline(value)

    @model_validator(mode="after")
    def check_selection(self) -> Self:
        if (self.selection == "selected") != bool(self.file_ids) or len(
            self.file_ids
        ) != len(set(self.file_ids)):
            raise ValueError("Укажите весь комплект или выберите документы")
        return self


class ProjectCard(BaseModel):
    id: int
    owner_id: int
    owner_name: str
    owner_active: bool
    has_predecessor: bool
    closed_by_name: str | None
    resolution: str | None
    close_reason: str | None
    closed_at: datetime | None
    name: str | None
    customer_name: str | None
    draft_version: int
    cycle_id: int
    cycle_number: int | None
    state: CycleState
    revision_id: int
    revision_number: int | None
    files: list[Document] = Field(default_factory=list)
    tasks: list[AssignmentView] = Field(default_factory=list)
    closed: bool
    started: bool
    fixed: bool

    @property
    def received(self) -> int:
        return sum(t.effective for t in self.tasks)

    @property
    def ordered_tasks(self) -> list[AssignmentView]:
        return sorted(
            self.tasks,
            key=lambda t: (t.answered_at is not None or t.revoked_at is not None, t.id),
        )

    @property
    def progress(self) -> str:
        n = self.received
        if n % 10 == 1 and n % 100 != 11:
            return f"Получен {n} ответ из {len(self.tasks)}"
        noun = "ответа" if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14 else "ответов"
        return f"Получено {n} {noun} из {len(self.tasks)}"

    @property
    def status(self) -> str:
        if self.closed:
            return "Закрыта"
        if self.state == CycleState.DRAFT:
            return "Доработка" if self.started else "Подготовка"
        return {
            CycleState.TECHNICAL: "Техническая проверка",
            CycleState.APPROVAL: "На утверждении",
            CycleState.APPROVED: "Утверждено",
            CycleState.RETURNED_BY_DEVELOPER: "Возврат разработчика",
            CycleState.RETURNED_BY_HEAD: "Возврат руководителя",
            CycleState.WITHDRAWN: "Отозвано",
            CycleState.STOPPED: "Остановлено",
        }[self.state]

    @property
    def terminal(self) -> bool:
        return self.closed or self.state == CycleState.APPROVED

    @property
    def withdrawable(self) -> bool:
        return not self.terminal and self.state in {
            CycleState.TECHNICAL,
            CycleState.APPROVAL,
        }

    @property
    def repeatable(self) -> bool:
        return not self.terminal and self.state in {
            CycleState.WITHDRAWN,
            CycleState.RETURNED_BY_DEVELOPER,
            CycleState.RETURNED_BY_HEAD,
        }

    @property
    def awaiting_approval(self) -> bool:
        return not self.terminal and self.state == CycleState.APPROVAL

    def may_close(self, viewer: Employee) -> bool:
        return (viewer.role == Role.MANAGER and viewer.id == self.owner_id) or (
            viewer.role == Role.HEAD and not self.owner_active
        )

    @property
    def editable(self) -> bool:
        return self.state == CycleState.DRAFT and not (self.closed or self.fixed)

    @property
    def editable_details(self) -> bool:
        return self.editable and not self.started


class Predecessor(DraftAction):
    predecessor_id: int = Field(gt=0, le=2147483647)


class ProjectLink(BaseModel):
    id: int
    name: str | None


class HistoryCycle(BaseModel):
    id: int
    number: int
    revision_id: int
    revision_number: int
    state: CycleState
    started_at: datetime
    submitted_at: datetime | None
    finished_at: datetime | None
    resolution: str | None
    actor: str | None
    files: list[Document]
    tasks: list[AssignmentView]
