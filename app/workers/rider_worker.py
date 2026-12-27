import logging
from datetime import datetime, timedelta, timezone
from sqlalchemy import or_, select
from ..config import settings
from ..database import SessionLocal
from ..models.entities import Rider
from .celery_app import celery_app

logger = logging.getLogger(__name__)


@celery_app.task(name="riders.mark_stale_offline")
def mark_stale_riders_offline() -> int:
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=settings.rider_stale_seconds)
    with SessionLocal() as db:
        stale_riders = db.scalars(
            select(Rider)
            .where(
                Rider.online.is_(True),
                or_(Rider.last_seen.is_(None), Rider.last_seen <= cutoff),
            )
            .order_by(Rider.id)
            .with_for_update(skip_locked=True)
        ).all()
        stale_ids = [rider.id for rider in stale_riders]
        for rider in stale_riders:
            rider.online = False
        db.commit()

    if stale_ids:
        logger.info("Marked %d riders offline after stale heartbeats", len(stale_ids))
    return len(stale_ids)
