from fastapi import APIRouter, Body, Depends
from sqlalchemy.orm import Session

from app.api.batches import _uuid
from app.api.deps import get_db, require_api_key
from app.schemas.http import FindingOut, ReviewIn
from app.services.review import decide, normalize_note

router = APIRouter(prefix="/findings", tags=["findings"], dependencies=[Depends(require_api_key)])


@router.post("/{finding_id}/accept", response_model=FindingOut)
def accept(
    finding_id: str,
    body: ReviewIn | None = Body(default=None),
    session: Session = Depends(get_db),
) -> FindingOut:
    return _decide(session, finding_id, "accepted", body)


@router.post("/{finding_id}/reject", response_model=FindingOut)
def reject(
    finding_id: str,
    body: ReviewIn | None = Body(default=None),
    session: Session = Depends(get_db),
) -> FindingOut:
    return _decide(session, finding_id, "rejected", body)


def _decide(session: Session, finding_id: str, decision: str, body: ReviewIn | None) -> FindingOut:
    note = normalize_note(None if body is None else body.note)
    return decide(
        session,
        _uuid(finding_id, "finding_not_found", "Finding not found."),
        decision,
        note,
    )
