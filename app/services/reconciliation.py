"""Lease reaper, dispatch sweeper, and batch-status repair.

Document rows stay authoritative. These jobs exist so a crashed worker or a lost
broker message cannot leave a document processing forever or a batch counter wrong.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.models import Batch, Document, ExtractionAttempt
from app.services.processing import apply_counter


def _expired_lease():
    return and_(
        Document.status == "processing",
        Document.locked_until.is_not(None),
        Document.locked_until < func.now(),
    )


def reap_expired_leases(session: Session) -> list[uuid.UUID]:
    """Return document ids that were put back on the queue. Failures are terminal here."""
    max_attempts = get_settings().extraction_max_attempts
    session.execute(
        update(ExtractionAttempt)
        .where(
            ExtractionAttempt.status == "running",
            ExtractionAttempt.document_id.in_(select(Document.id).where(_expired_lease())),
        )
        .values(status="abandoned", finished_at=func.now(), error_code="lease_expired")
    )

    requeued = session.execute(
        update(Document)
        .where(_expired_lease(), Document.attempt_count < max_attempts)
        .values(
            status="queued",
            processing_token=None,
            locked_until=None,
            dispatch_pending=True,
            dispatch_after=None,
            error_code="lease_expired",
            error_message="Processing lease expired before the document finished.",
            updated_at=func.now(),
        )
        .returning(Document.id)
    ).scalars().all()

    failed_rows = session.execute(
        update(Document)
        .where(_expired_lease(), Document.attempt_count >= max_attempts)
        .values(
            status="failed",
            processing_token=None,
            locked_until=None,
            dispatch_pending=False,
            error_code="lease_expired",
            error_message="Processing lease expired after the last attempt.",
            finished_at=func.now(),
            updated_at=func.now(),
        )
        .returning(Document.id, Document.batch_id)
    ).all()
    for _document_id, batch_id in failed_rows:
        apply_counter(session, batch_id, failed_delta=1)
    return list(requeued)


def claim_for_dispatch(session: Session, *, grace: timedelta, hold: timedelta) -> list[uuid.UUID]:
    """Pick queued documents whose broker message never landed, and hold them so we do not stampede."""
    return list(
        session.execute(
            update(Document)
            .where(
                Document.status == "queued",
                Document.dispatch_pending.is_(True),
                Document.created_at < func.now() - grace,
                or_(Document.dispatch_after.is_(None), Document.dispatch_after <= func.now()),
            )
            .values(dispatch_after=func.now() + hold, updated_at=func.now())
            .returning(Document.id)
        ).scalars().all()
    )


def reconcile_batches(session: Session) -> int:
    """Rewrite open and recently finished batch projections from document rows."""
    batches = session.scalars(
        select(Batch).where(
            or_(
                Batch.status.in_(("queued", "processing")),
                and_(
                    Batch.status.in_(("completed", "completed_with_errors")),
                    Batch.completed_at.is_not(None),
                    Batch.completed_at >= func.now() - timedelta(hours=1),
                ),
            )
        )
    ).all()
    if not batches:
        return 0

    now = session.scalar(select(func.now()))
    repaired = 0
    for batch in batches:
        counts = dict(
            session.execute(
                select(Document.status, func.count())
                .where(Document.batch_id == batch.id)
                .group_by(Document.status)
            ).all()
        )
        extracted = int(counts.get("extracted", 0))
        failed = int(counts.get("failed", 0))
        skipped = int(counts.get("skipped", 0))
        queued = int(counts.get("queued", 0))
        processing = int(counts.get("processing", 0))
        terminal = extracted + failed + skipped
        changed = (
            batch.processed_count != extracted
            or batch.failed_count != failed
            or batch.skipped_count != skipped
        )
        batch.processed_count = extracted
        batch.failed_count = failed
        batch.skipped_count = skipped

        if batch.total_documents > 0 and terminal >= batch.total_documents and queued == 0 and processing == 0:
            new_status = "completed_with_errors" if failed else "completed"
            if batch.status != new_status or batch.completed_at is None:
                changed = True
            batch.status = new_status
            if batch.completed_at is None:
                batch.completed_at = now
        elif queued or processing:
            new_status = "processing" if processing or extracted or failed else "queued"
            if batch.status != new_status:
                changed = True
                batch.completed_at = None
            batch.status = new_status

        if changed:
            batch.updated_at = now
            repaired += 1
    return repaired
