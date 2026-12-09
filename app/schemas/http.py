"""HTTP request and response models."""

from __future__ import annotations

from datetime import datetime
from typing import Generic, TypeVar
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

T = TypeVar("T")


class ErrorBody(BaseModel):
    error_code: str
    message: str
    details: dict = Field(default_factory=dict)


class VariableOut(BaseModel):
    name: str
    description: str | None = None


class BatchOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str | None
    status: str
    variables: list[VariableOut]
    total_documents: int
    processed_count: int
    failed_count: int
    skipped_count: int
    error_code: str | None
    error_message: str | None
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None


class BatchCreateResult(BatchOut):
    """Accepted batch. Work may already be finished when the worker is inline."""


class FindingOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    variable_name: str
    value: str
    review_status: str
    review_note: str | None
    reviewed_at: datetime | None


class DocumentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    batch_id: UUID
    relative_path: str
    status: str
    media_type: str | None
    size_bytes: int
    attempt_count: int
    error_code: str | None
    error_message: str | None
    started_at: datetime | None
    finished_at: datetime | None


class DocumentDetail(DocumentOut):
    findings: list[FindingOut]


class ReviewIn(BaseModel):
    note: str | None = None


class Page(BaseModel, Generic[T]):
    items: list[T]
    total: int
    limit: int
    offset: int
