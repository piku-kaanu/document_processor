"""Read models for batch and document status."""

from __future__ import annotations

import uuid

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.db.models import BATCH_STATUSES, Batch, Document, Finding
from app.schemas.http import BatchOut, DocumentDetail, DocumentOut, FindingOut, Page


def list_batches(session: Session, *, status: str | None, limit: int, offset: int) -> Page[BatchOut]:
    if status is not None and status not in BATCH_STATUSES:
        raise AppError("validation_error", "Unknown batch status.", details={"status": status})
    filters = []
    if status is not None:
        filters.append(Batch.status == status)
    total = session.scalar(select(func.count()).select_from(Batch).where(*filters)) or 0
    rows = session.scalars(
        select(Batch).where(*filters).order_by(Batch.created_at.desc(), Batch.id).limit(limit).offset(offset)
    ).all()
    return Page(
        items=[BatchOut.model_validate(row) for row in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


def get_batch(session: Session, batch_id: uuid.UUID) -> BatchOut:
    batch = session.get(Batch, batch_id)
    if batch is None:
        raise AppError("batch_not_found", "Batch not found.", status_code=404)
    return BatchOut.model_validate(batch)


def list_documents(session: Session, batch_id: uuid.UUID, *, limit: int, offset: int) -> Page[DocumentOut]:
    if session.get(Batch, batch_id) is None:
        raise AppError("batch_not_found", "Batch not found.", status_code=404)
    total = session.scalar(select(func.count()).select_from(Document).where(Document.batch_id == batch_id)) or 0
    rows = session.scalars(
        select(Document)
        .where(Document.batch_id == batch_id)
        .order_by(Document.relative_path, Document.id)
        .limit(limit)
        .offset(offset)
    ).all()
    return Page(
        items=[DocumentOut.model_validate(row) for row in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


def get_document(session: Session, document_id: uuid.UUID) -> DocumentDetail:
    document = session.get(Document, document_id)
    if document is None:
        raise AppError("document_not_found", "Document not found.", status_code=404)
    batch = session.get(Batch, document.batch_id)
    findings = session.scalars(select(Finding).where(Finding.document_id == document.id)).all()
    order = {item["name"]: index for index, item in enumerate(batch.variables if batch else [])}
    ordered = sorted(findings, key=lambda finding: (order.get(finding.variable_name, 10_000), finding.variable_name))
    payload = DocumentOut.model_validate(document).model_dump()
    payload["findings"] = [FindingOut.model_validate(finding) for finding in ordered]
    return DocumentDetail(**payload)
