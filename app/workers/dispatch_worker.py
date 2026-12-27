import logging
from datetime import datetime, timezone
from sqlalchemy import select
from ..database import SessionLocal
from ..models.entities import DispatchOffer, DispatchOutbox, Order, OrderStatus
from ..services.dispatch import create_next_offer, OFFER_SECONDS
from .celery_app import celery_app

logger = logging.getLogger(__name__)


@celery_app.task(name="dispatch.publish_pending")
def publish_pending_dispatch() -> int:
    published = 0
    with SessionLocal() as db:
        jobs = db.scalars(
            select(DispatchOutbox)
            .where(DispatchOutbox.published_at.is_(None), DispatchOutbox.completed_at.is_(None))
            .order_by(DispatchOutbox.id)
            .with_for_update(skip_locked=True)
            .limit(100)
        ).all()
        for job in jobs:
            try:
                task = dispatch_order_ready.apply_async(args=[job.order_id])
                job.task_id = task.id
                job.published_at = datetime.now(timezone.utc)
                job.publish_attempts += 1
                job.last_error = None
                published += 1
            except Exception as exc:
                job.publish_attempts += 1
                job.last_error = str(exc)[:1000]
                logger.exception("Could not publish dispatch job for order %s", job.order_id)
        db.commit()
    return published


@celery_app.task(name="dispatch.order_ready", bind=True)
def dispatch_order_ready(self, order_id: str) -> str:
    db = SessionLocal()
    try:
        try:
            offer = create_next_offer(db, order_id)
        except Exception as exc:
            mark_dispatch_failure(order_id, str(exc), self.request.id)
            if self.request.retries >= 24:
                reset_dispatch_job(order_id, str(exc))
                raise
            raise self.retry(exc=exc, countdown=5, max_retries=24)
        if offer is None:
            current_order = db.get(Order, order_id)
            if (
                current_order is None
                or current_order.status != OrderStatus.READY
                or current_order.rider_id is not None
            ):
                mark_dispatch_complete(order_id, self.request.id)
                return "not_dispatchable"
            mark_dispatch_failure(
                order_id,
                "No eligible rider is currently available",
                self.request.id,
            )
            if self.request.retries >= 24:
                reset_dispatch_job(order_id, "No eligible rider is currently available")
                raise RuntimeError("Dispatch retry limit reached without an eligible rider")
            raise self.retry(
                exc=RuntimeError("No eligible rider is currently available"),
                countdown=5,
                max_retries=24,
            )
        expire_offer.apply_async(args=[offer.id], countdown=OFFER_SECONDS)
        mark_dispatch_complete(order_id, self.request.id)
        return offer.id
    finally:
        db.close()


def mark_dispatch_failure(order_id: str, error: str, task_id: str | None) -> None:
    with SessionLocal() as status_db:
        job = status_db.scalar(select(DispatchOutbox).where(DispatchOutbox.order_id == order_id))
        if job is not None:
            job.task_id = task_id
            job.last_error = error[:1000]
            status_db.commit()


def reset_dispatch_job(order_id: str, error: str) -> None:
    with SessionLocal() as status_db:
        job = status_db.scalar(select(DispatchOutbox).where(DispatchOutbox.order_id == order_id))
        if job is not None:
            job.published_at = None
            job.last_error = error[:1000]
            status_db.commit()


def mark_dispatch_complete(order_id: str, task_id: str | None) -> None:
    with SessionLocal() as status_db:
        job = status_db.scalar(select(DispatchOutbox).where(DispatchOutbox.order_id == order_id))
        if job is not None:
            job.task_id = task_id
            job.completed_at = datetime.now(timezone.utc)
            job.last_error = None
            status_db.commit()


@celery_app.task(name="dispatch.expire_offer", bind=True)
def expire_offer(self, offer_id: str) -> str:
    db = SessionLocal()
    reschedule_after = None
    dispatch_order_id = None
    already_expired = False
    try:
        order_id = db.scalar(
            select(DispatchOffer.order_id).where(DispatchOffer.id == offer_id)
        )
        if order_id is None:
            return "ignored"

        order = db.execute(
            select(Order)
            .where(Order.id == order_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        offer = db.execute(
            select(DispatchOffer)
            .where(DispatchOffer.id == offer_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if offer is None or offer.accepted:
            return "ignored"

        expires_at = offer.expires_at
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        remaining = (expires_at - datetime.now(timezone.utc)).total_seconds()
        if remaining > 0:
            reschedule_after = remaining
        else:
            already_expired = offer.expired
            if not offer.expired:
                offer.expired = True
                db.commit()
            if order is not None and order.status == OrderStatus.READY and order.rider_id is None:
                dispatch_order_id = order_id
    finally:
        db.close()

    if reschedule_after is not None:
        try:
            expire_offer.apply_async(args=[offer_id], countdown=reschedule_after)
        except Exception as exc:
            raise self.retry(exc=exc, countdown=2, max_retries=5)
        return "rescheduled"
    if dispatch_order_id is None:
        return "not_dispatchable"
    try:
        dispatch_order_ready.delay(dispatch_order_id)
    except Exception as exc:
        raise self.retry(exc=exc, countdown=2, max_retries=5)
    return "already_expired" if already_expired else "expired"
