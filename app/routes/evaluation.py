from fastapi import APIRouter, Depends, HTTPException
from datetime import datetime, timezone
import logging
from pydantic import BaseModel, Field
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from ..config import settings
from ..database import get_db
from ..models.entities import Restaurant, Rider, User, UserRole
from ..services.location import redis_client
from ..utils.security import create_token

router = APIRouter(prefix="/api/eval", tags=["evaluation"])
logger = logging.getLogger(__name__)


class NearPoint(BaseModel):
    lat: float = Field(ge=-90, le=90, allow_inf_nan=False)
    lng: float = Field(ge=-180, le=180, allow_inf_nan=False)


class ActorRequest(BaseModel):
    riders: int = Field(default=100, ge=0)
    restaurants: int = Field(default=10, ge=0)
    customers: int = Field(default=50, ge=0)
    near: NearPoint
    rider_capacity: int = Field(default=2, ge=1)


@router.post("/actors")
def create_actors(body: ActorRequest, db: Session = Depends(get_db)):
    if not settings.enable_eval_endpoints:
        raise HTTPException(status_code=404, detail="Evaluation endpoints are disabled")
    try:
        actor_groups = (
            ([f"rider_{i + 1}" for i in range(body.riders)], UserRole.RIDER),
            ([f"restaurant_{i + 1}" for i in range(body.restaurants)], UserRole.RESTAURANT),
            ([f"customer_{i + 1}" for i in range(body.customers)], UserRole.CUSTOMER),
        )
        for actor_ids, role in actor_groups:
            for actor_id in actor_ids:
                user = db.get(User, actor_id)
                if user is None:
                    db.add(User(id=actor_id, role=role))
                elif user.role != role:
                    raise HTTPException(
                        status_code=409,
                        detail=f"Actor {actor_id} already has a different role",
                    )

        # Persist all parent users before adding rows that reference users.id.
        db.flush()

        rider_output = []
        rider_locations = []
        for i in range(body.riders):
            rider_id = f"rider_{i + 1}"
            rider = db.get(Rider, rider_id)
            if rider is None:
                rider = Rider(id=rider_id, capacity=body.rider_capacity)
                db.add(rider)
            rider.capacity = body.rider_capacity
            rider.online = True
            offset = (i % 20 - 10) * 0.001
            lat = min(90, max(-90, body.near.lat + offset))
            lng = min(180, max(-180, body.near.lng + offset))
            rider.lat, rider.lng = lat, lng
            rider.last_seen = datetime.now(timezone.utc)
            rider_locations.append((rider_id, lat, lng, rider.last_seen))
            rider_output.append({
                "id": rider_id,
                "token": create_token(rider_id, "rider"),
                "capacity": body.rider_capacity,
            })

        restaurant_output = []
        for i in range(body.restaurants):
            restaurant_id = f"restaurant_{i + 1}"
            restaurant = db.get(Restaurant, restaurant_id)
            if restaurant is None:
                restaurant = Restaurant(id=restaurant_id, lat=body.near.lat, lng=body.near.lng)
                db.add(restaurant)
            else:
                restaurant.lat = body.near.lat
                restaurant.lng = body.near.lng
            restaurant_output.append({
                "id": restaurant_id,
                "token": create_token(restaurant_id, "restaurant"),
            })

        customer_output = [
            {"id": f"customer_{i + 1}", "token": create_token(f"customer_{i + 1}", "customer")}
            for i in range(body.customers)
        ]

        db.commit()

        redis = redis_client()
        for rider_id, lat, lng, last_seen in rider_locations:
            redis.geoadd("riders:geo", (lng, lat, rider_id))
            redis.hset(
                f"rider:{rider_id}",
                mapping={"lat": lat, "lng": lng, "seen": last_seen.isoformat()},
            )
            redis.expire(f"rider:{rider_id}", settings.rider_stale_seconds)

        return {
            "riders": rider_output,
            "restaurants": restaurant_output,
            "customers": customer_output,
        }
    except HTTPException:
        db.rollback()
        raise
    except SQLAlchemyError as exc:
        db.rollback()
        logger.exception("Database error while creating evaluation actors")
        raise HTTPException(status_code=500, detail="Failed to create evaluation actors") from exc
    except Exception as exc:
        db.rollback()
        logger.exception("Unexpected error while creating evaluation actors")
        raise HTTPException(status_code=500, detail="Failed to create evaluation actors") from exc
