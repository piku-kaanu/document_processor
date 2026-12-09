"""Scheduled repair jobs. Beat must run as a single replica."""

from datetime import timedelta

from app.db.session import session_scope
from app.services.reconciliation import claim_for_dispatch, reap_expired_leases, reconcile_batches
from app.workers.celery_app import celery_app


def _enqueue(document_ids) -> None:
    from app.workers.tasks import enqueue_documents

    enqueue_documents(document_ids, stable_ids=False)


@celery_app.task(name="app.workers.maintenance.reap_expired_leases")
def reap_expired_leases_task() -> int:
    with session_scope() as session:
        document_ids = reap_expired_leases(session)
    _enqueue(document_ids)
    return len(document_ids)


@celery_app.task(name="app.workers.maintenance.reconcile_batches")
def reconcile_batches_task() -> int:
    with session_scope() as session:
        return reconcile_batches(session)


@celery_app.task(name="app.workers.maintenance.dispatch_pending_documents")
def dispatch_pending_documents() -> int:
    with session_scope() as session:
        document_ids = claim_for_dispatch(
            session,
            grace=timedelta(seconds=30),
            hold=timedelta(seconds=120),
        )
    _enqueue(document_ids)
    return len(document_ids)
