from datetime import datetime, timezone
import logging
import redis
from sqlalchemy.orm import Session
from ..config import settings
from ..models.entities import Rider

logger = logging.getLogger(__name__)


def redis_client() -> redis.Redis:
    return redis.Redis.from_url(settings.redis_url, decode_responses=True)


def update_rider_location(db: Session, rider_id: str, lat: float, lng: float) -> Rider:
    rider = db.get(Rider, rider_id)
    if rider is None:
        raise LookupError("Rider not found")
    now = datetime.now(timezone.utc)
    rider.lat = lat
    rider.lng = lng
    rider.last_seen = now
    rider.online = True
    client = redis_client()
    try:
        client.geoadd("riders:geo", (lng, lat, rider_id))
        client.hset(f"rider:{rider_id}", mapping={"lat": lat, "lng": lng, "seen": now.isoformat()})
        client.expire(f"rider:{rider_id}", settings.rider_stale_seconds)
    except redis.RedisError:
        db.rollback()
        raise
    db.commit()
    try:
        client.publish(f"tracking:rider:{rider_id}", f"{lat},{lng}")
    except redis.RedisError:
        logger.exception("Rider location stored but tracking notification failed for %s", rider_id)
    return rider
