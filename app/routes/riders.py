from datetime import datetime, timezone
import redis
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session
from ..database import get_db
from ..config import settings
from ..models.entities import DispatchOffer, Order, OrderStatus, Rider, User, UserRole
from ..schemas.common import Location
from ..services.location import update_rider_location
from ..services.dispatch import rider_active_load
from ..utils.security import get_current_user

router = APIRouter(prefix="/api/riders", tags=["riders"])


@router.post("/{rider_id}/location")
def update_location(
    rider_id: str,
    body: Location,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if user.role != UserRole.RIDER or user.id != rider_id:
        raise HTTPException(status_code=403, detail="Rider mismatch")
    try:
        update_rider_location(db, rider_id, body.lat, body.lng)
    except LookupError:
        raise HTTPException(status_code=404, detail="Rider not found")
    except redis.RedisError as exc:
        db.rollback()
        raise HTTPException(
            status_code=503,
            detail="Location storage unavailable; heartbeat was not recorded",
        ) from exc
    return {"ok": True}


@router.get("/{rider_id}/offers")
def get_offers(
    rider_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if user.role != UserRole.RIDER or user.id != rider_id:
        raise HTTPException(status_code=403, detail="Rider mismatch")
    now = datetime.now(timezone.utc)
    offers = db.scalars(
        select(DispatchOffer).where(
            DispatchOffer.rider_id == rider_id,
            DispatchOffer.accepted == False,
            DispatchOffer.expired == False,
            DispatchOffer.expires_at > now,
        )
    ).all()
    return {"offers": [{"offer_id": o.id, "order_id": o.order_id} for o in offers]}


@router.post("/{rider_id}/offers/{offer_id}/accept")
def accept_offer(
    rider_id: str,
    offer_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if user.role != UserRole.RIDER or user.id != rider_id:
        raise HTTPException(status_code=403, detail="Rider mismatch")
    offer = db.get(DispatchOffer, offer_id)
    if offer is None:
        raise HTTPException(status_code=404, detail="Offer not found")
    if offer.rider_id != rider_id:
        raise HTTPException(status_code=403, detail="Offer belongs to another rider")
    order = db.execute(
        select(Order)
        .where(Order.id == offer.order_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    rider = db.execute(
        select(Rider)
        .where(Rider.id == rider_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    offer = db.execute(
        select(DispatchOffer)
        .where(DispatchOffer.id == offer_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if rider is None:
        raise HTTPException(status_code=404, detail="Rider not found")
    if offer is None:
        raise HTTPException(status_code=404, detail="Offer not found")
    if offer.accepted or offer.expired:
        raise HTTPException(status_code=409, detail="Offer is no longer active")
    expires_at = offer.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at <= datetime.now(timezone.utc):
        offer.expired = True
        db.commit()
        raise HTTPException(status_code=410, detail="Offer expired")
    if order is None or order.status != OrderStatus.READY:
        raise HTTPException(status_code=409, detail="Order is no longer dispatchable")
    if order.rider_id is not None:
        raise HTTPException(status_code=409, detail="Order already assigned")
    if not order.paid:
        raise HTTPException(status_code=402, detail="Payment required")
    last_seen = rider.last_seen
    if not rider.online or last_seen is None:
        raise HTTPException(status_code=409, detail="Rider is offline")
    if last_seen.tzinfo is None:
        last_seen = last_seen.replace(tzinfo=timezone.utc)
    if (datetime.now(timezone.utc) - last_seen).total_seconds() > settings.rider_stale_seconds:
        raise HTTPException(status_code=409, detail="Rider location is stale")
    if rider_active_load(db, rider_id) >= rider.capacity:
        raise HTTPException(status_code=409, detail="Rider capacity exceeded")
    order.rider_id = rider_id
    offer.accepted = True
    db.query(DispatchOffer).filter(
        DispatchOffer.order_id == order.id,
        DispatchOffer.id != offer.id,
        DispatchOffer.accepted == False,
        DispatchOffer.expired == False,
    ).update({"expired": True})
    db.commit()
    return {"id": order.id, "status": order.status.value, "rider_id": rider_id}
