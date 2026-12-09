"""Batch upload and status."""

from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, Header, Query, Response, UploadFile
from sqlalchemy.orm import Session

from app.api.deps import get_db, require_api_key
from app.core.config import get_settings
from app.core.errors import AppError
from app.schemas.http import BatchOut, DocumentOut, Page
from app.services.ingestion import create_batch
from app.services.queries import get_batch, list_batches, list_documents

router = APIRouter(prefix="/batches", tags=["batches"], dependencies=[Depends(require_api_key)])


@router.post("", status_code=202, response_model=BatchOut)
def create(
    response: Response,
    file: UploadFile = File(...),
    payload: str = Form(...),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    session: Session = Depends(get_db),
) -> BatchOut:
    path, digest = _spool_upload(file, get_settings().max_zip_bytes)
    try:
        batch = create_batch(
            session,
            upload_path=path,
            upload_sha256=digest,
            raw_payload=payload,
            idempotency_key=_clean_idempotency_key(idempotency_key),
        )
    finally:
        path.unlink(missing_ok=True)
    response.headers["Location"] = f"/api/v1/batches/{batch.id}"
    return BatchOut.model_validate(batch)


@router.get("", response_model=Page[BatchOut])
def list_all(
    status: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    session: Session = Depends(get_db),
) -> Page[BatchOut]:
    return list_batches(session, status=status, limit=limit, offset=offset)


@router.get("/{batch_id}", response_model=BatchOut)
def retrieve(batch_id: str, session: Session = Depends(get_db)) -> BatchOut:
    return get_batch(session, _uuid(batch_id, "batch_not_found", "Batch not found."))


@router.get("/{batch_id}/documents", response_model=Page[DocumentOut])
def documents(
    batch_id: str,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    session: Session = Depends(get_db),
) -> Page[DocumentOut]:
    return list_documents(
        session,
        _uuid(batch_id, "batch_not_found", "Batch not found."),
        limit=limit,
        offset=offset,
    )


def _uuid(value: str, code: str, message: str):
    from uuid import UUID

    try:
        return UUID(value)
    except ValueError as exc:
        raise AppError(code, message, status_code=404) from exc


def _clean_idempotency_key(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if len(cleaned) > 200:
        raise AppError("validation_error", "Idempotency-Key is too long.", details={"limit": 200})
    return cleaned


def _spool_upload(upload: UploadFile, max_bytes: int) -> tuple[Path, str]:
    hasher = hashlib.sha256()
    total = 0
    descriptor, name = tempfile.mkstemp(suffix=".zip")
    path = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            while True:
                chunk = upload.file.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise AppError(
                        "zip_too_large",
                        "The ZIP exceeds the upload size limit.",
                        details={"limit": max_bytes, "actual": total},
                    )
                hasher.update(chunk)
                handle.write(chunk)
        if total == 0:
            raise AppError("zip_invalid", "The upload is empty.")
        return path, hasher.hexdigest()
    except Exception:
        path.unlink(missing_ok=True)
        raise
