from datetime import datetime, timedelta, timezone
from sqlalchemy import select, func
from sqlalchemy.orm import Session
from ..config import settings
from ..models.entities import Order, OrderStatus, Rider, DispatchOffer
from .location import redis_client

OFFER_SECONDS = 30
def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def rider_active_load(db: Session, rider_id: str) -> int:
    return db.scalar(
        select(func.count(Order.id)).where(
            Order.rider_id == rider_id,
            Order.status.in_([OrderStatus.READY, OrderStatus.PICKED_UP]),
        )
    ) or 0


def expire_active_offers(db: Session, order_id: str) -> None:
    now = datetime.now(timezone.utc)
    offers = db.scalars(
        select(DispatchOffer).where(
            DispatchOffer.order_id == order_id,
            DispatchOffer.accepted == False,
            DispatchOffer.expired == False,
        )
    ).all()
    for offer in offers:
        if _utc(offer.expires_at) <= now:
            offer.expired = True
    db.flush()


def create_next_offer(db: Session, order_id: str) -> DispatchOffer | None:
    order = db.execute(select(Order).where(Order.id == order_id).with_for_update()).scalar_one_or_none()
    if order is None or order.status != OrderStatus.READY or order.rider_id is not None:
        return None

    expire_active_offers(db, order_id)
    active_offer = db.scalar(
        select(DispatchOffer).where(
            DispatchOffer.order_id == order_id,
            DispatchOffer.accepted.is_(False),
            DispatchOffer.expired.is_(False),
            DispatchOffer.expires_at > datetime.now(timezone.utc),
        )
    )
    if active_offer is not None:
        db.commit()
        return active_offer
    return create_offer_near_location(db, order)


def create_offer_near_location(db: Session, order: Order) -> DispatchOffer | None:
    from ..models.entities import Restaurant
    restaurant = db.get(Restaurant, order.restaurant_id)
    if restaurant is None:
        return None

    # Keep active offers out of the candidate list so they continue to reserve
    # rider capacity. Expired/rejected offers are history, not a permanent ban:
    # if no never-tried eligible rider is available, a rider can be offered the
    # order again once the previous reservation has ended.
    prior_offer_ids = set(db.scalars(
        select(DispatchOffer.rider_id).where(
            DispatchOffer.order_id == order.id,
        )
    ).all())
    active_offer_ids = set(db.scalars(
        select(DispatchOffer.rider_id).where(
            DispatchOffer.order_id == order.id,
            DispatchOffer.accepted.is_(False),
            DispatchOffer.expired.is_(False),
            DispatchOffer.expires_at > datetime.now(timezone.utc),
        )
    ).all())

    candidate_ids = redis_client().geosearch(
        "riders:geo",
        longitude=restaurant.lng,
        latitude=restaurant.lat,
        radius=10,
        unit="km",
        sort="asc",
    )

    # Prefer an eligible rider who has not seen this order yet. Recycle a
    # previously offered rider only after exhausting those candidates.
    candidates = [rider_id for rider_id in candidate_ids if rider_id not in active_offer_ids]
    candidates.sort(key=lambda rider_id: rider_id in prior_offer_ids)
    for rider_id in candidates:
        # Scope each rider lock to one candidate to avoid retaining rejected locks.
        candidate_tx = db.begin_nested()
        rider = db.execute(select(Rider).where(Rider.id == rider_id).with_for_update()).scalar_one_or_none()
        if rider is None or not rider.online:
            candidate_tx.rollback()
            continue
        if rider.last_seen is None or (datetime.now(timezone.utc) - _utc(rider.last_seen)).total_seconds() > settings.rider_stale_seconds:
            candidate_tx.rollback()
            continue
        active_offers = db.scalar(
            select(func.count(DispatchOffer.id)).where(
                DispatchOffer.rider_id == rider_id,
                DispatchOffer.accepted.is_(False),
                DispatchOffer.expired.is_(False),
                DispatchOffer.expires_at > datetime.now(timezone.utc),
            )
        ) or 0
        if rider_active_load(db, rider_id) + active_offers >= rider.capacity:
            candidate_tx.rollback()
            continue
        offer = DispatchOffer(
            order_id=order.id,
            rider_id=rider_id,
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=OFFER_SECONDS),
        )
        db.add(offer)
        candidate_tx.commit()
        db.commit()
        db.refresh(offer)
        redis_client().publish(f"offers:{rider_id}", offer.id)
        return offer
    db.commit()
    return None
