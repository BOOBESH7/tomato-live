import hashlib
import json
import logging
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy import select, update
from sqlalchemy.orm import Session
from ..database import get_db
from ..models.entities import (
    DispatchOffer, DispatchOutbox, IdempotencyKey, Order, OrderStatus, OrderStatusHistory,
    Restaurant, User, UserRole,
)
from ..schemas.common import OrderCreate, StatusUpdate
from ..utils.security import get_current_user
from ..workers.dispatch_worker import dispatch_order_ready

router = APIRouter(prefix="/api/orders", tags=["orders"])
logger = logging.getLogger(__name__)

TRANSITIONS = {
    OrderStatus.PLACED: {OrderStatus.ACCEPTED, OrderStatus.CANCELLED},
    OrderStatus.ACCEPTED: {OrderStatus.READY, OrderStatus.CANCELLED},
    OrderStatus.READY: {OrderStatus.PICKED_UP, OrderStatus.CANCELLED},
    OrderStatus.PICKED_UP: {OrderStatus.DELIVERED, OrderStatus.CANCELLED},
    OrderStatus.DELIVERED: set(),
    OrderStatus.CANCELLED: set(),
}


@router.post("")
def create_order(
    body: OrderCreate,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if not idempotency_key:
        raise HTTPException(status_code=400, detail="Idempotency-Key header required")
    if user.role != UserRole.CUSTOMER:
        raise HTTPException(status_code=403, detail="Only customers can create orders")
    scoped_key = hashlib.sha256(
        f"{len(user.id)}:{user.id}{idempotency_key}".encode(),
    ).hexdigest()
    request_hash = hashlib.sha256(
        json.dumps(body.model_dump(mode="json"), sort_keys=True, separators=(",", ":")).encode(),
    ).hexdigest()
    existing = db.get(IdempotencyKey, scoped_key)
    if existing:
        if existing.request_hash != request_hash:
            raise HTTPException(status_code=409, detail="Idempotency-Key was already used with a different request")
        return existing.response_json
    restaurant = db.get(Restaurant, body.restaurant_id)
    if restaurant is None:
        raise HTTPException(status_code=404, detail="Restaurant not found")
    total = body.total
    if total is None:
        raise HTTPException(status_code=422, detail="Order total is required")
    order = Order(
        customer_id=user.id,
        restaurant_id=body.restaurant_id,
        total=float(total),
        delivery_lat=body.delivery_lat,
        delivery_lng=body.delivery_lng,
        items={"items": [item.model_dump(mode="json") for item in body.items]},
    )
    try:
        db.add(order)
        db.flush()
        response = {"id": order.id, "status": order.status.value, "total": order.total}
        db.add(OrderStatusHistory(
            order_id=order.id, from_status=None, to_status=OrderStatus.PLACED, changed_by=user.id,
        ))
        db.add(IdempotencyKey(
            key=scoped_key, request_hash=request_hash, response_json=response,
        ))
        db.commit()
    except Exception:
        db.rollback()
        winner = db.get(IdempotencyKey, scoped_key)
        if winner is not None:
            if winner.request_hash != request_hash:
                raise HTTPException(
                    status_code=409,
                    detail="Idempotency-Key was already used with a different request",
                )
            return winner.response_json
        raise
    return response


@router.post("/{order_id}/status")
def update_status(
    order_id: str,
    body: StatusUpdate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    order = db.execute(select(Order).where(Order.id == order_id).with_for_update()).scalar_one_or_none()
    if order is None:
        raise HTTPException(status_code=404, detail="Order not found")
    try:
        target = OrderStatus(body.status.upper())
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid order status")
    if target not in TRANSITIONS.get(order.status, set()):
        raise HTTPException(status_code=409, detail=f"Illegal transition {order.status.value} -> {target.value}")
    if target == OrderStatus.ACCEPTED:
        if user.role != UserRole.RESTAURANT or user.id != order.restaurant_id:
            raise HTTPException(status_code=403, detail="Restaurant must accept the order")
        if not order.paid:
            raise HTTPException(status_code=402, detail="Payment required before acceptance")
    elif target in {OrderStatus.READY, OrderStatus.PICKED_UP, OrderStatus.DELIVERED}:
        if target == OrderStatus.READY:
            if user.role != UserRole.RESTAURANT or user.id != order.restaurant_id:
                raise HTTPException(status_code=403, detail="Only the order restaurant can mark it ready")
        elif user.role != UserRole.RIDER or order.rider_id != user.id:
            raise HTTPException(status_code=403, detail="Only the assigned rider can update this status")
    elif target == OrderStatus.CANCELLED:
        customer_may_cancel = user.role == UserRole.CUSTOMER and user.id == order.customer_id
        restaurant_may_cancel = user.role == UserRole.RESTAURANT and user.id == order.restaurant_id
        if not (customer_may_cancel or restaurant_may_cancel):
            raise HTTPException(status_code=403, detail="Only the order customer or restaurant can cancel it")
        if order.status in {OrderStatus.PICKED_UP, OrderStatus.DELIVERED}:
            raise HTTPException(status_code=409, detail="Order cannot be cancelled after pickup")
    old = order.status
    order.status = target
    db.add(OrderStatusHistory(
        order_id=order.id, from_status=old, to_status=target,
        changed_by=user.id, reason=body.reason,
    ))
    if target == OrderStatus.READY:
        db.add(DispatchOutbox(order_id=order.id))
    elif target == OrderStatus.CANCELLED:
        db.execute(
            update(DispatchOffer)
            .where(
                DispatchOffer.order_id == order.id,
                DispatchOffer.accepted.is_(False),
                DispatchOffer.expired.is_(False),
            )
            .values(expired=True)
        )
    db.commit()
    if target == OrderStatus.READY:
        try:
            task = dispatch_order_ready.delay(order.id)
            outbox = db.scalar(select(DispatchOutbox).where(DispatchOutbox.order_id == order.id))
            if outbox is not None:
                outbox.task_id = task.id if task is not None else None
                outbox.published_at = datetime.now(timezone.utc)
                outbox.publish_attempts += 1
                outbox.last_error = None
                db.commit()
        except Exception:
            db.rollback()
            logger.exception("Dispatch enqueue failed for order %s; outbox will retry", order.id)
    return {"id": order.id, "status": order.status.value}


@router.get("/{order_id}")
def get_order(order_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    order = db.get(Order, order_id)
    if order is None:
        raise HTTPException(status_code=404, detail="Order not found")
    if user.role == UserRole.CUSTOMER and user.id != order.customer_id:
        raise HTTPException(status_code=403, detail="Order belongs to another customer")
    if user.role == UserRole.RESTAURANT and user.id != order.restaurant_id:
        raise HTTPException(status_code=403, detail="Order belongs to another restaurant")
    if user.role == UserRole.RIDER and order.rider_id != user.id:
        raise HTTPException(status_code=403, detail="Order is not assigned to this rider")
    return {
        "id": order.id,
        "status": order.status.value,
        "total": order.total,
        "customer_id": order.customer_id,
        "restaurant_id": order.restaurant_id,
        "rider_id": order.rider_id,
    }
