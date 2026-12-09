"""Per-document task.

Mapped to the production incidents: the claim ignores a duplicate delivery, the
completion fence ignores a stale worker, and retries back off instead of hammering
the extractor. A lost message is picked up by the dispatch sweeper, not by
prefetching more work.
"""

from __future__ import annotations

import uuid
from uuid import UUID

from sqlalchemy import func, update

from app.db.models import Document
from app.db.session import session_scope
from app.services.processing import run_document
from app.workers.celery_app import celery_app


@celery_app.task(bind=True, name="app.workers.tasks.process_document", max_retries=20)
def process_document(self, document_id: str) -> str:
    result = run_document(UUID(document_id))
    if result.outcome == "retry":
        raise self.retry(countdown=result.countdown or 5, max_retries=20)
    return result.outcome


def enqueue_documents(document_ids: list[UUID], *, stable_ids: bool = True) -> None:
    if not document_ids:
        return
    sent: list[UUID] = []
    for document_id in document_ids:
        task_id = str(document_id) if stable_ids else f"{document_id}:{uuid.uuid4()}"
        process_document.apply_async(args=[str(document_id)], task_id=task_id)
        sent.append(document_id)
    with session_scope() as session:
        session.execute(
            update(Document)
            .where(Document.id.in_(sent))
            .values(dispatch_pending=False, updated_at=func.now())
        )
