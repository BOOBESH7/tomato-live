import asyncio
import json
import time
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from ..database import SessionLocal, get_db
from ..models.entities import Order, User, UserRole
from ..services.tracking import snapshot
from ..utils.security import get_current_user

router = APIRouter(prefix="/api/orders", tags=["tracking"])

TRACKING_POLL_SECONDS = 2.0
TRACKING_KEEPALIVE_SECONDS = 15.0


@router.get(
    "/{order_id}/track",
    response_class=StreamingResponse,
    responses={
        200: {
            "description": "Server-Sent Events tracking stream",
            "content": {"text/event-stream": {"schema": {"type": "string"}}},
        }
    },
)
async def track_order(
    order_id: str,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    order = db.get(Order, order_id)
    if order is None:
        raise HTTPException(status_code=404, detail="Order not found")
    permitted = (
        user.role == UserRole.CUSTOMER and user.id == order.customer_id
        or user.role == UserRole.RESTAURANT and user.id == order.restaurant_id
        or user.role == UserRole.RIDER and user.id == order.rider_id
    )
    if not permitted:
        raise HTTPException(status_code=403, detail="Not authorized to track this order")
    db.close()

    def read_snapshot():
        with SessionLocal() as stream_db:
            current = stream_db.get(Order, order_id)
            return None if current is None else snapshot(stream_db, current)

    async def stream():
        last_snapshot = None
        last_keepalive = time.monotonic()
        while not await request.is_disconnected():
            current_snapshot = await asyncio.to_thread(read_snapshot)
            if current_snapshot is None:
                break
            if current_snapshot != last_snapshot:
                yield "event: tracking\n" + "data: " + json.dumps(current_snapshot) + "\n\n"
                last_snapshot = current_snapshot
                if current_snapshot["status"] in {"DELIVERED", "CANCELLED"}:
                    break
            elif time.monotonic() - last_keepalive >= TRACKING_KEEPALIVE_SECONDS:
                yield ": keep-alive\n\n"
                last_keepalive = time.monotonic()
            await asyncio.sleep(TRACKING_POLL_SECONDS)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
