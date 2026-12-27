import hmac
import hashlib
import math
import time
from fastapi import HTTPException, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from ..config import settings
from ..models.entities import Order, PaymentEvent


def verify_signature(raw_body: bytes, signature: str) -> None:
    try:
        parts = dict(part.split("=", 1) for part in signature.split(","))
        if set(parts) != {"t", "v1"}:
            raise ValueError("Unexpected signature fields")
        timestamp = int(parts["t"])
        supplied = parts["v1"]
        if len(supplied) != 64 or any(char not in "0123456789abcdef" for char in supplied):
            raise ValueError("Invalid digest")
    except (ValueError, IndexError):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid signature format")
    if abs(int(time.time()) - timestamp) > settings.webhook_tolerance_seconds:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Stale webhook")
    expected = hmac.new(
        settings.webhook_secret.encode(),
        str(timestamp).encode() + b"." + raw_body,
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(expected, supplied):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid signature")


def process_payment(db: Session, event_id: str, event_type: str, order_id: str, amount: float) -> bool:
    if event_type not in {"payment.succeeded", "payment.failed"}:
        raise ValueError("Unsupported payment event type")
    if not math.isfinite(amount) or amount < 0:
        raise ValueError("Payment amount must be a finite non-negative number")
    existing = db.get(PaymentEvent, event_id)
    if existing:
        return False
    order = db.get(Order, order_id)
    if order is None:
        raise LookupError("Order not found")
    event = PaymentEvent(id=event_id, event_type=event_type, order_id=order_id, amount=amount)
    if event_type == "payment.succeeded" and abs(order.total - amount) > 0.01:
        raise ValueError("Payment amount does not match order total")
    db.add(event)
    if event_type == "payment.succeeded":
        order.paid = True
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        if db.get(PaymentEvent, event_id) is not None:
            return False
        raise
    return True
