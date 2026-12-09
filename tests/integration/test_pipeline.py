"""Worker claim, fence, retries, reaper, and reconciler."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import select, update

from app.db.models import Batch, Document, Finding
from app.db.session import session_scope
from app.services.processing import claim_document, complete_document, run_document
from app.services.reconciliation import claim_for_dispatch, reap_expired_leases, reconcile_batches
from tests.support import seed_batch


def _batch(batch_id):
    with session_scope() as session:
        batch = session.get(Batch, batch_id)
        return {
            "status": batch.status,
            "processed": batch.processed_count,
            "failed": batch.failed_count,
            "skipped": batch.skipped_count,
            "total": batch.total_documents,
        }


def _document(document_id):
    with session_scope() as session:
        document = session.get(Document, document_id)
        return {
            "status": document.status,
            "attempts": document.attempt_count,
            "token": document.processing_token,
            "error_code": document.error_code,
        }


def _findings(document_id):
    with session_scope() as session:
        rows = session.scalars(select(Finding).where(Finding.document_id == document_id)).all()
        return [(row.variable_name, row.value, row.review_status) for row in rows]


def test_run_extracts_and_second_claim_is_a_noop():
    batch_id, document_ids = seed_batch()
    result = run_document(document_ids[0])
    assert result.outcome == "extracted"
    assert _batch(batch_id)["status"] == "completed"
    assert _batch(batch_id)["processed"] == 1
    assert len(_findings(document_ids[0])) == 1

    with session_scope() as session:
        claimed = claim_document(session, document_ids[0], uuid4())
    assert claimed is None
    assert _document(document_ids[0])["attempts"] == 1


def test_completion_fence_uses_the_claim_token():
    batch_id, document_ids = seed_batch()
    token = uuid4()
    with session_scope() as session:
        claimed = claim_document(session, document_ids[0], token)
    assert claimed is not None
    assert _document(document_ids[0])["token"] == token
    from app.extraction.base import ExtractedValue

    with session_scope() as session:
        wrong = complete_document(session, document_ids[0], uuid4(), [ExtractedValue("effective_date", "nope")], 1)
    assert wrong.outcome == "ignored"
    assert _findings(document_ids[0]) == []

    with session_scope() as session:
        right = complete_document(
            session,
            document_ids[0],
            token,
            [ExtractedValue("effective_date", "2024-05-01")],
            1,
        )
    assert right.outcome == "extracted"
    assert _findings(document_ids[0]) == [("effective_date", "2024-05-01", "pending")]
    assert _batch(batch_id)["status"] == "completed"


def test_parallel_completion_counts_both_documents():
    batch_id, document_ids = seed_batch(2)
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = [future.result().outcome for future in [pool.submit(run_document, document_id) for document_id in document_ids]]
    assert outcomes == ["extracted", "extracted"]
    state = _batch(batch_id)
    assert state["processed"] == 2
    assert state["status"] == "completed"


def test_retries_then_fail_the_batch(monkeypatch):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "mock_failure_rate", 1)
    batch_id, document_ids = seed_batch()
    outcomes = [run_document(document_ids[0]).outcome for _ in range(3)]
    assert outcomes == ["retry", "retry", "failed"]
    assert _document(document_ids[0])["status"] == "failed"
    assert _findings(document_ids[0]) == []
    state = _batch(batch_id)
    assert state["failed"] == 1
    assert state["status"] == "completed_with_errors"


def test_timeout_is_a_retry(monkeypatch):
    from app.core.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "mock_timeout_rate", 1)
    monkeypatch.setattr(settings, "extraction_timeout_s", 0.01)
    _batch_id, document_ids = seed_batch()
    result = run_document(document_ids[0])
    assert result.outcome == "retry"
    assert _document(document_ids[0])["error_code"] == "extraction_timeout"


def test_reaper_requeues_then_fails_at_max_attempts():
    batch_id, document_ids = seed_batch()
    past = datetime.now(timezone.utc) - timedelta(hours=1)
    with session_scope() as session:
        session.execute(
            update(Document)
            .where(Document.id == document_ids[0])
            .values(status="processing", attempt_count=1, locked_until=past, processing_token=uuid4())
        )
        requeued = reap_expired_leases(session)
    assert requeued == document_ids
    assert _document(document_ids[0])["status"] == "queued"

    with session_scope() as session:
        session.execute(
            update(Document)
            .where(Document.id == document_ids[0])
            .values(status="processing", attempt_count=3, locked_until=past, processing_token=uuid4())
        )
        reap_expired_leases(session)
    assert _document(document_ids[0])["status"] == "failed"
    assert _batch(batch_id)["status"] == "completed_with_errors"
    assert _batch(batch_id)["failed"] == 1


def test_reconciler_repairs_counters_and_dispatch_hold():
    batch_id, document_ids = seed_batch()
    with session_scope() as session:
        session.execute(
            update(Document).where(Document.id == document_ids[0]).values(status="extracted")
        )
        session.execute(
            update(Batch).where(Batch.id == batch_id).values(status="processing", processed_count=0)
        )
        repaired = reconcile_batches(session)
    assert repaired == 1
    assert _batch(batch_id) == {
        "status": "completed",
        "processed": 1,
        "failed": 0,
        "skipped": 0,
        "total": 1,
    }

    fresh_batch, fresh_docs = seed_batch()
    with session_scope() as session:
        assert claim_for_dispatch(session, grace=timedelta(seconds=30), hold=timedelta(seconds=120)) == []
        session.execute(
            update(Document)
            .where(Document.id == fresh_docs[0])
            .values(created_at=datetime.now(timezone.utc) - timedelta(minutes=5))
        )
        claimed = claim_for_dispatch(session, grace=timedelta(seconds=30), hold=timedelta(seconds=120))
        again = claim_for_dispatch(session, grace=timedelta(seconds=30), hold=timedelta(seconds=120))
    assert claimed == fresh_docs
    assert again == []
    assert fresh_batch is not None


def test_reviewed_finding_is_not_overwritten():
    from app.extraction.base import ExtractedValue
    from app.services.review import decide

    batch_id, document_ids = seed_batch()
    run_document(document_ids[0])
    finding_id = _finding_id(document_ids[0])
    with session_scope() as session:
        decided = decide(session, finding_id, "accepted", "ok")
    assert decided.review_status == "accepted"
    original = _findings(document_ids[0])[0][1]

    token = uuid4()
    with session_scope() as session:
        session.execute(
            update(Document)
            .where(Document.id == document_ids[0])
            .values(status="processing", processing_token=token, locked_until=datetime.now(timezone.utc) + timedelta(minutes=5))
        )
        complete_document(
            session,
            document_ids[0],
            token,
            [ExtractedValue("effective_date", "1999-01-01")],
            1,
        )
    assert _findings(document_ids[0])[0] == ("effective_date", original, "accepted")
    assert batch_id is not None


def _finding_id(document_id):
    with session_scope() as session:
        return session.scalar(select(Finding.id).where(Finding.document_id == document_id))
