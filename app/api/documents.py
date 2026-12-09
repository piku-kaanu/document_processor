from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.api.batches import _uuid
from app.api.deps import get_db, require_api_key
from app.schemas.http import DocumentDetail
from app.services.queries import get_document

router = APIRouter(prefix="/documents", tags=["documents"], dependencies=[Depends(require_api_key)])


@router.get("/{document_id}", response_model=DocumentDetail)
def retrieve(document_id: str, session: Session = Depends(get_db)) -> DocumentDetail:
    return get_document(session, _uuid(document_id, "document_not_found", "Document not found."))
