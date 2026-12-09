"""Create a batch from a ZIP and enqueue one task per processable document."""

from __future__ import annotations

import logging
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.errors import AppError
from app.db.models import Batch, Document
from app.services.archive import limits_from_settings, stage_zip
from app.services.variables import fingerprint, parse_variables
from app.storage import get_storage

logger = logging.getLogger(__name__)


def create_batch(
    session,
    *,
    upload_path: Path,
    upload_sha256: str,
    raw_payload: str,
    idempotency_key: str | None,
) -> Batch:
    name, variables = parse_variables(raw_payload)
    request_fingerprint = fingerprint(variables, upload_sha256)
    if idempotency_key:
        existing = _matching_batch(session, idempotency_key, request_fingerprint)
        if existing is not None:
            return existing

    batch_id = _new_id()
    storage = get_storage()
    prefix = f"batches/{batch_id}"
    try:
        storage.put_file(f"{prefix}/source.zip", upload_path)
        staged = stage_zip(upload_path, batch_id, storage, limits_from_settings())
        batch = Batch(
            id=batch_id,
            name=name,
            status="queued",
            variables=[variable.as_dict() for variable in variables],
            total_documents=len(staged),
            processed_count=0,
            failed_count=0,
            skipped_count=sum(1 for item in staged if item.status == "skipped"),
            idempotency_key=idempotency_key,
            request_fingerprint=request_fingerprint,
            source_archive_key=f"{prefix}/source.zip",
            source_checksum_sha256=upload_sha256,
        )
        session.add(batch)
        for item in staged:
            session.add(
                Document(
                    id=item.id,
                    batch_id=batch_id,
                    relative_path=item.relative_path,
                    checksum_sha256=item.checksum_sha256,
                    storage_key=item.storage_key,
                    media_type=item.media_type,
                    size_bytes=item.size_bytes,
                    status=item.status,
                    attempt_count=0,
                    dispatch_pending=item.status == "queued",
                    error_code=item.error_code,
                    error_message=item.error_message,
                )
            )
        queued_ids = [item.id for item in staged if item.status == "queued"]
        session.commit()
    except IntegrityError:
        session.rollback()
        storage.delete_prefix(prefix)
        if idempotency_key:
            existing = _matching_batch(session, idempotency_key, request_fingerprint)
            if existing is not None:
                return existing
        raise
    except Exception:
        session.rollback()
        storage.delete_prefix(prefix)
        raise

    try:
        from app.workers.tasks import enqueue_documents

        enqueue_documents(queued_ids)
    except Exception:
        logger.exception("enqueue failed; the dispatch sweeper will retry", extra={"batch_id": str(batch_id)})

    session.expire_all()
    created = session.get(Batch, batch_id)
    if created is None:
        raise AppError("internal_error", "Batch disappeared after create.", status_code=500)
    return created


def _matching_batch(session, idempotency_key: str, request_fingerprint: str) -> Batch | None:
    existing = session.scalar(select(Batch).where(Batch.idempotency_key == idempotency_key))
    if existing is None:
        return None
    if existing.request_fingerprint != request_fingerprint:
        raise AppError(
            "idempotency_conflict",
            "This Idempotency-Key was already used with a different request.",
            status_code=409,
        )
    return existing


def _new_id():
    from uuid import uuid4

    return uuid4()
