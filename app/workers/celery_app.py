"""Celery application.

Prefetch is 1 and acknowledgements are late so a worker cannot reserve the rest of a
batch and a crash returns the message. Time limits sit above the extraction timeout
and below the database lease, which lets the reaper recover a hard kill.
"""

from celery import Celery
from celery.signals import setup_logging, worker_process_init

from app.core.config import get_settings
from app.core.logging import configure_logging
from app.db.session import dispose_engine

settings = get_settings()

celery_app = Celery("document_processor", broker=settings.redis_url)
celery_app.conf.update(
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_ignore_result=True,
    task_store_eager_result=False,
    task_always_eager=settings.celery_task_always_eager,
    task_eager_propagates=False,
    broker_connection_retry_on_startup=True,
    task_soft_time_limit=int(settings.extraction_timeout_s) + 15,
    task_time_limit=int(settings.extraction_timeout_s) + 30,
    timezone="UTC",
    enable_utc=True,
    beat_schedule={
        "reap-expired-leases": {
            "task": "app.workers.maintenance.reap_expired_leases",
            "schedule": 30.0,
        },
        "reconcile-batches": {
            "task": "app.workers.maintenance.reconcile_batches",
            "schedule": 60.0,
        },
        "dispatch-pending-documents": {
            "task": "app.workers.maintenance.dispatch_pending_documents",
            "schedule": 60.0,
        },
    },
)


@setup_logging.connect
def _configure_worker_logging(**_kwargs) -> None:
    configure_logging(get_settings().log_level)


@worker_process_init.connect
def _reset_db_pool_after_fork(**_kwargs) -> None:
    dispose_engine()


# Register tasks after the app object exists. Import the worker module before the
# maintenance module so a cold start does not touch a half-initialized task module.
import app.workers.tasks  # noqa: E402,F401
import app.workers.maintenance  # noqa: E402,F401
