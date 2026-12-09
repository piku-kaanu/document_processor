"""Accept or reject one finding.

The conditional update makes two reviewers racing on the same finding safe.
Repeating the same decision is a no-op. The opposite decision conflicts.
Once any finding on a document is decided, later extraction writes leave values alone.
"""

from __future__ import annotations

import uuid

from sqlalchemy import func, update
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.db.models import Document, Finding
from app.schemas.http import FindingOut


def decide(session: Session, finding_id: uuid.UUID, decision: str, note: str | None) -> FindingOut:
    finding = session.get(Finding, finding_id)
    if finding is None:
        raise AppError("finding_not_found", "Finding not found.", status_code=404)
    if finding.review_status == decision:
        return FindingOut.model_validate(finding)

    document = session.get(Document, finding.document_id)
    if document is None or document.status != "extracted":
        raise AppError("review_conflict", "The document is not ready for review.", status_code=409)
    if finding.review_status != "pending":
        raise AppError(
            "review_conflict",
            "The finding already has a different decision.",
            status_code=409,
            details={"review_status": finding.review_status},
        )

    result = session.execute(
        update(Finding)
        .where(Finding.id == finding_id, Finding.review_status == "pending")
        .values(
            review_status=decision,
            review_note=note,
            reviewed_at=func.now(),
            updated_at=func.now(),
        )
    )
    session.commit()
    session.refresh(finding)
    if result.rowcount == 1 or finding.review_status == decision:
        return FindingOut.model_validate(finding)
    raise AppError(
        "review_conflict",
        "The finding already has a different decision.",
        status_code=409,
        details={"review_status": finding.review_status},
    )


def normalize_note(note: str | None) -> str | None:
    if note is None:
        return None
    cleaned = note.strip()
    if not cleaned:
        return None
    if len(cleaned) > 2000:
        raise AppError("validation_error", "Note is too long.", details={"limit": 2000})
    return cleaned

