"""Claim, extract, and finish one document.

The conditional claim and the completion fence are what stop double processing.
Batch counters move in the same transaction as the document's terminal status.
The extractor is never called while a database transaction is open.
"""

from __future__ import annotations

import logging
import random
import uuid
from dataclasses import dataclass
from datetime import timedelta

from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import and_, case, func, literal, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.core.config import get_settings
from app.db.models import Batch, Document, ExtractionAttempt, Finding
from app.db.session import session_scope
from app.extraction.base import ExtractedValue, ExtractionError, ExtractionTimeout, Variable
from app.extraction.http import HttpExtractionClient
from app.extraction.mock import MockExtractionClient
from app.storage import get_storage

logger = logging.getLogger(__name__)

MAX_VALUE_CHARS = 8000


@dataclass(frozen=True)
class ProcessResult:
    outcome: str
    countdown: float | None = None


@dataclass(frozen=True)
class ClaimedDocument:
    id: uuid.UUID
    batch_id: uuid.UUID
    storage_key: str
    relative_path: str
    attempt: int
    variables: tuple[Variable, ...]


def backoff_seconds(attempt: int) -> float:
    """Exponential backoff with jitter. `attempt` is the 1-based try that just failed."""
    base = min(5 * (2 ** max(attempt - 1, 0)), 60)
    return base + random.uniform(0, base * 0.2)


def build_client():
    settings = get_settings()
    if settings.extraction_backend == "http":
        return HttpExtractionClient(settings.extraction_http_url)
    if settings.extraction_backend == "mock":
        return MockExtractionClient(get_storage())
    raise ExtractionError("extraction_not_configured", f"Unknown extraction backend '{settings.extraction_backend}'.")


def run_document(document_id: uuid.UUID) -> ProcessResult:
    token = uuid.uuid4()
    claimed: ClaimedDocument | None = None
    try:
        with session_scope() as session:
            claimed = claim_document(session, document_id, token)
        if claimed is None:
            logger.info("claim skipped", extra={"document_id": str(document_id)})
            return ProcessResult("ignored")

        error: ExtractionError | None = None
        values: list[ExtractedValue] | None = None
        started = _monotonic()
        try:
            values = build_client().extract(
                document_id=claimed.id,
                storage_key=claimed.storage_key,
                variables=list(claimed.variables),
                timeout_s=get_settings().extraction_timeout_s,
            )
            _require_complete_values(claimed.variables, values)
        except SoftTimeLimitExceeded as exc:
            error = ExtractionTimeout(str(exc) or "Worker soft time limit exceeded.")
        except ExtractionError as exc:
            error = exc
        except Exception as exc:  # noqa: BLE001 - record and retry; the reaper covers a hard kill
            logger.exception("extraction crashed", extra={"document_id": str(document_id), "batch_id": str(claimed.batch_id)})
            error = ExtractionError("extraction_failed", str(exc)[:500] or "Extraction failed.")

        latency_ms = int((_monotonic() - started) * 1000)
        if error is not None:
            with session_scope() as session:
                result = fail_document(session, document_id, token, error, latency_ms)
        else:
            assert values is not None
            with session_scope() as session:
                result = complete_document(session, document_id, token, values, latency_ms)
        logger.info(
            "document %s",
            result.outcome,
            extra={"document_id": str(document_id), "batch_id": str(claimed.batch_id)},
        )
        return result
    except SoftTimeLimitExceeded:
        logger.exception("soft time limit during bookkeeping", extra={"document_id": str(document_id)})
        if claimed is not None:
            try:
                with session_scope() as session:
                    return fail_document(
                        session,
                        document_id,
                        token,
                        ExtractionTimeout("Worker soft time limit exceeded."),
                        None,
                    )
            except Exception:
                logger.exception("failed to record soft time limit", extra={"document_id": str(document_id)})
        return ProcessResult("ignored")


def claim_document(session, document_id: uuid.UUID, token: uuid.UUID) -> ClaimedDocument | None:
    settings = get_settings()
    lease = timedelta(seconds=settings.lease_seconds)
    updated = session.execute(
        update(Document)
        .where(
            Document.id == document_id,
            Document.status.in_(("queued", "processing")),
            (Document.locked_until.is_(None)) | (Document.locked_until < func.now()),
        )
        .values(
            status="processing",
            processing_token=token,
            locked_until=func.now() + lease,
            attempt_count=Document.attempt_count + 1,
            started_at=func.now(),
            finished_at=None,
            error_code=None,
            error_message=None,
            dispatch_pending=False,
            updated_at=func.now(),
        )
        .returning(
            Document.id,
            Document.batch_id,
            Document.storage_key,
            Document.relative_path,
            Document.attempt_count,
        )
    ).mappings().first()
    if updated is None:
        return None

    session.execute(
        update(Batch)
        .where(Batch.id == updated["batch_id"], Batch.status == "queued")
        .values(status="processing", updated_at=func.now())
    )
    raw_variables = session.scalar(select(Batch.variables).where(Batch.id == updated["batch_id"])) or []
    variables = tuple(
        Variable(name=item["name"], description=item.get("description"))
        for item in raw_variables
    )
    session.add(
        ExtractionAttempt(
            document_id=updated["id"],
            attempt=updated["attempt_count"],
            token=token,
            status="running",
        )
    )
    return ClaimedDocument(
        id=updated["id"],
        batch_id=updated["batch_id"],
        storage_key=updated["storage_key"],
        relative_path=updated["relative_path"],
        attempt=updated["attempt_count"],
        variables=variables,
    )


def complete_document(
    session,
    document_id: uuid.UUID,
    token: uuid.UUID,
    values: list[ExtractedValue],
    latency_ms: int | None,
) -> ProcessResult:
    document = session.scalar(select(Document).where(Document.id == document_id).with_for_update())
    if document is None or document.processing_token != token or document.status != "processing":
        _finish_attempt(session, token, "abandoned", "lost_fence", latency_ms)
        return ProcessResult("ignored")

    reviewed = session.scalar(
        select(func.count())
        .select_from(Finding)
        .where(Finding.document_id == document.id, Finding.review_status != "pending")
    )
    if not reviewed:
        by_name = {item.name: item.value for item in values}
        raw_variables = session.scalar(select(Batch.variables).where(Batch.id == document.batch_id)) or []
        for item in raw_variables:
            _upsert_finding(session, document, item["name"], by_name[item["name"]])

    now = _db_now(session)
    document.status = "extracted"
    document.finished_at = now
    document.locked_until = None
    document.processing_token = None
    document.error_code = None
    document.error_message = None
    document.updated_at = now
    _finish_attempt(session, token, "succeeded", None, latency_ms)
    apply_counter(session, document.batch_id, processed_delta=1)
    return ProcessResult("extracted")


def fail_document(
    session,
    document_id: uuid.UUID,
    token: uuid.UUID,
    error: ExtractionError,
    latency_ms: int | None,
) -> ProcessResult:
    document = session.scalar(select(Document).where(Document.id == document_id).with_for_update())
    if document is None or document.processing_token != token or document.status != "processing":
        return ProcessResult("ignored")

    message = str(error)[:2000]
    _finish_attempt(session, token, "failed", error.code, latency_ms)
    now = _db_now(session)
    max_attempts = get_settings().extraction_max_attempts
    if document.attempt_count >= max_attempts:
        document.status = "failed"
        document.error_code = error.code
        document.error_message = message
        document.finished_at = now
        document.locked_until = None
        document.processing_token = None
        document.dispatch_pending = False
        document.updated_at = now
        apply_counter(session, document.batch_id, failed_delta=1)
        return ProcessResult("failed")

    countdown = backoff_seconds(document.attempt_count)
    document.status = "queued"
    document.error_code = error.code
    document.error_message = message
    document.locked_until = None
    document.processing_token = None
    document.dispatch_pending = True
    document.dispatch_after = now + timedelta(seconds=countdown)
    document.updated_at = now
    return ProcessResult("retry", countdown=countdown)


def apply_counter(session, batch_id: uuid.UUID, *, processed_delta: int = 0, failed_delta: int = 0) -> None:
    """Atomic projection update. Uses the pre-update column values, so concurrent finishers cannot lose a count."""
    processed = Batch.processed_count + processed_delta
    failed = Batch.failed_count + failed_delta
    terminal = processed + failed + Batch.skipped_count
    done = and_(Batch.total_documents > 0, terminal >= Batch.total_documents)
    has_failures = failed > 0
    session.execute(
        update(Batch)
        .where(Batch.id == batch_id)
        .values(
            processed_count=processed,
            failed_count=failed,
            updated_at=func.now(),
            status=case(
                (and_(done, has_failures), literal("completed_with_errors")),
                (done, literal("completed")),
                else_=literal("processing"),
            ),
            completed_at=case(
                (and_(done, Batch.completed_at.is_(None)), func.now()),
                else_=Batch.completed_at,
            ),
        )
    )


def _upsert_finding(session, document: Document, variable_name: str, value: str) -> None:
    if len(value) > MAX_VALUE_CHARS:
        raise ExtractionError("validation_failed", f"Value for '{variable_name}' is too long.")
    statement = pg_insert(Finding).values(
        id=uuid.uuid4(),
        document_id=document.id,
        batch_id=document.batch_id,
        variable_name=variable_name,
        value=value,
        review_status="pending",
        created_at=func.now(),
        updated_at=func.now(),
    )
    statement = statement.on_conflict_do_update(
        constraint="uq_findings_document_variable",
        set_={"value": statement.excluded.value, "updated_at": func.now()},
        where=Finding.review_status == "pending",
    )
    session.execute(statement)


def _finish_attempt(session, token: uuid.UUID, status: str, error_code: str | None, latency_ms: int | None) -> None:
    session.execute(
        update(ExtractionAttempt)
        .where(ExtractionAttempt.token == token, ExtractionAttempt.status == "running")
        .values(
            status=status,
            error_code=error_code,
            latency_ms=latency_ms,
            finished_at=func.now(),
        )
    )


def _require_complete_values(variables: tuple[Variable, ...], values: list[ExtractedValue]) -> None:
    by_name = {item.name: item.value for item in values}
    missing = [variable.name for variable in variables if not by_name.get(variable.name)]
    if missing:
        raise ExtractionError("validation_failed", "Missing values for: " + ", ".join(missing))
    for variable in variables:
        if len(by_name[variable.name]) > MAX_VALUE_CHARS:
            raise ExtractionError("validation_failed", f"Value for '{variable.name}' is too long.")


def _db_now(session):
    value = session.scalar(select(func.now()))
    if value is None:
        raise RuntimeError("database clock unavailable")
    return value


def _monotonic() -> float:
    import time

    return time.monotonic()
