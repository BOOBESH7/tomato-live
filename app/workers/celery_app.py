from celery import Celery
from ..config import settings

celery_app = Celery(
    "tomato_live",
    broker=settings.celery_broker_url,
    backend=settings.celery_result_backend,
)
celery_app.conf.task_track_started = True
celery_app.conf.task_serializer = "json"
celery_app.conf.result_serializer = "json"
celery_app.conf.accept_content = ["json"]
celery_app.conf.imports = (
    "app.workers.dispatch_worker",
    "app.workers.rider_worker",
)
celery_app.conf.task_acks_late = True
celery_app.conf.task_reject_on_worker_lost = True
celery_app.conf.worker_prefetch_multiplier = 1
celery_app.conf.beat_schedule = {
    "publish-dispatch-outbox": {
        "task": "dispatch.publish_pending",
        "schedule": 5.0,
    },
    "mark-stale-riders-offline": {
        "task": "riders.mark_stale_offline",
        "schedule": 5.0,
    },
}
