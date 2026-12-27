import logging
import math
from datetime import datetime, timezone
import redis
from sqlalchemy.orm import Session
from ..config import settings
from ..models.entities import Order, Rider
from ..services.location import redis_client
from .eta import estimate_eta_seconds

logger = logging.getLogger(__name__)


def snapshot(db: Session, order: Order) -> dict:
    rider_location = None
    if order.rider_id:
        rider = db.get(Rider, order.rider_id)
        last_seen = rider.last_seen if rider is not None else None
        if last_seen is not None and last_seen.tzinfo is None:
            last_seen = last_seen.replace(tzinfo=timezone.utc)
        age = (
            (datetime.now(timezone.utc) - last_seen).total_seconds()
            if last_seen is not None
            else None
        )
        if (
            rider is not None
            and rider.online
            and age is not None
            and 0 <= age <= settings.rider_stale_seconds
        ):
            try:
                values = redis_client().hgetall(f"rider:{order.rider_id}")
            except redis.RedisError:
                logger.exception("Could not read tracking location for rider %s", order.rider_id)
                values = {}
            if "lat" in values and "lng" in values:
                try:
                    lat = float(values["lat"])
                    lng = float(values["lng"])
                except (TypeError, ValueError):
                    logger.warning("Ignoring invalid cached coordinates for rider %s", order.rider_id)
                else:
                    if (
                        math.isfinite(lat)
                        and math.isfinite(lng)
                        and -90 <= lat <= 90
                        and -180 <= lng <= 180
                    ):
                        rider_location = {"lat": lat, "lng": lng}
                    else:
                        logger.warning("Ignoring out-of-range cached coordinates for rider %s", order.rider_id)
    eta = 0 if order.status.value == "DELIVERED" else None
    if rider_location and order.status.value not in {"DELIVERED", "CANCELLED"}:
        eta = estimate_eta_seconds(
            rider_location["lat"], rider_location["lng"],
            order.delivery_lat, order.delivery_lng,
        )
    return {
        "order_id": order.id,
        "status": order.status.value,
        "rider_location": rider_location,
        "eta_seconds": eta,
    }
