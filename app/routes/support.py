import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session
from ..database import get_db
from ..models.entities import Order, OrderStatus, OrderStatusHistory, User, UserRole
from ..utils.security import get_current_user
from ..services.tracking import snapshot
from ..services.ollama_support import (
    OllamaUnavailable,
    SupportToolResult,
    execute_support_tools,
)

router = APIRouter(prefix="/api/support", tags=["support"])
logger = logging.getLogger(__name__)


class SupportRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    order_id: str = Field(min_length=1, max_length=128)
    question: str = Field(min_length=1, max_length=1000)


def classify_delay(order: Order) -> str:
    if order.delay_reason:
        reason = order.delay_reason.casefold()
        if "payment" in reason:
            return "Awaiting payment or restaurant acceptance"
        if any(term in reason for term in ("restaurant", "kitchen", "prepar")):
            return "Restaurant processing is delaying the order"
        if any(term in reason for term in ("rider", "dispatch", "offer", "assign")):
            return "Waiting for rider dispatch"
        return "An operational delay has been recorded"
    if order.status == OrderStatus.PLACED:
        return "Awaiting payment or restaurant acceptance"
    if order.status == OrderStatus.ACCEPTED:
        return "Restaurant is preparing the order"
    if order.status == OrderStatus.READY and order.rider_id is None:
        return "Waiting for an available rider"
    if order.status == OrderStatus.READY:
        return "Rider is assigned and waiting to pick up the order"
    if order.status == OrderStatus.PICKED_UP:
        return "Rider is traveling to the delivery location"
    if order.status == OrderStatus.DELIVERED:
        return "No delay: order is delivered"
    if order.status == OrderStatus.CANCELLED:
        return "Order was cancelled"
    return "No delay reason available"


def answer_question(
    order: Order,
    question: str,
    tracking: dict,
    recorded_statuses: set[OrderStatus],
) -> str:
    text = question.casefold()
    status = order.status
    accepted_statuses = {
        OrderStatus.ACCEPTED,
        OrderStatus.READY,
        OrderStatus.PICKED_UP,
        OrderStatus.DELIVERED,
    }

    if any(term in text for term in ("picked up", "pick up", "pickup", "collected")):
        if recorded_statuses & {OrderStatus.PICKED_UP, OrderStatus.DELIVERED}:
            return "Yes. The order has been picked up by its assigned rider."
        if status == OrderStatus.CANCELLED:
            return "No pickup is recorded for this cancelled order."
        return f"Not yet. The current order status is {status.value}."

    if "accept" in text:
        if recorded_statuses & accepted_statuses:
            if status == OrderStatus.CANCELLED:
                return "Yes. The restaurant accepted the order before it was cancelled."
            return "Yes. The restaurant has accepted the order."
        if status == OrderStatus.CANCELLED:
            return "No restaurant acceptance is recorded before cancellation."
        return f"Not yet. The current order status is {status.value}."

    if any(term in text for term in ("where", "track", "location")):
        if status == OrderStatus.DELIVERED:
            return "The order has been delivered; live rider location is no longer available."
        if status == OrderStatus.CANCELLED:
            return "The order was cancelled; live rider tracking is no longer available."
        if order.rider_id is None:
            return f"Your order is {status.value}; no rider is assigned yet."
        location = tracking["rider_location"]
        if location is None:
            return (
                f"Your order is {status.value}; a rider is assigned, "
                "but their latest location is unavailable."
            )
        answer = (
            f"Your order is {status.value}; the rider's latest reported "
            f"location is latitude {location['lat']}, longitude {location['lng']}."
        )
        eta_seconds = tracking["eta_seconds"]
        if eta_seconds is not None:
            answer += f" The estimated delivery time is about {max(1, round(eta_seconds / 60))} minutes."
        return answer

    if any(term in text for term in ("late", "delay", "why")):
        reason = classify_delay(order)
        return (
            f"Current operational delay classification: {reason}. "
            "The system does not store a delivery deadline, so it cannot confirm whether the order is late."
        )

    if any(term in text for term in ("eta", "arrival", "when")):
        eta_seconds = tracking["eta_seconds"]
        if eta_seconds is None:
            return "A reliable delivery ETA is currently unavailable."
        if status == OrderStatus.DELIVERED:
            return "The order has already been delivered."
        return f"The estimated delivery time is about {max(1, round(eta_seconds / 60))} minutes."

    if "status" in text or "order" in text:
        return f"Your current order status is {status.value}."
    return (
        f"Your current order status is {status.value}, "
        "but I do not have enough order data to answer that question."
    )


def load_recorded_statuses(db: Session, order: Order) -> set[OrderStatus]:
    statuses = set(
        db.scalars(
            select(OrderStatusHistory.to_status).where(
                OrderStatusHistory.order_id == order.id
            )
        )
    )
    statuses.add(order.status)
    return statuses


def answer_from_tool(
    order: Order,
    tool: SupportToolResult,
    tracking: dict,
    recorded_statuses: set[OrderStatus],
) -> str:
    if tool.name == "get_order_status":
        if tool.intent == "current_status":
            return f"Your current order status is {tool.result['status']}."
        if tool.intent == "restaurant_acceptance":
            accepted = recorded_statuses & {
                OrderStatus.ACCEPTED,
                OrderStatus.READY,
                OrderStatus.PICKED_UP,
                OrderStatus.DELIVERED,
            }
            if accepted:
                if order.status == OrderStatus.CANCELLED:
                    return "Yes. The restaurant accepted the order before it was cancelled."
                return "Yes. The restaurant has accepted the order."
            if order.status == OrderStatus.CANCELLED:
                return "No restaurant acceptance is recorded before cancellation."
            return f"Not yet. The current order status is {order.status.value}."
        if recorded_statuses & {OrderStatus.PICKED_UP, OrderStatus.DELIVERED}:
            return "Yes. The order has been picked up by its assigned rider."
        if order.status == OrderStatus.CANCELLED:
            return "No pickup is recorded for this cancelled order."
        return f"Not yet. The current order status is {order.status.value}."

    if tool.name == "get_fresh_rider_tracking":
        if tool.intent == "eta":
            if order.status == OrderStatus.DELIVERED:
                return "The order has already been delivered."
            eta_seconds = tracking["eta_seconds"]
            if eta_seconds is None:
                return "A reliable delivery ETA is currently unavailable."
            return f"The estimated delivery time is about {max(1, round(eta_seconds / 60))} minutes."
        if order.status == OrderStatus.DELIVERED:
            return "The order has been delivered; live rider location is no longer available."
        if order.status == OrderStatus.CANCELLED:
            return "The order was cancelled; live rider tracking is no longer available."
        if order.rider_id is None:
            return f"Your order is {order.status.value}; no rider is assigned yet."
        location = tracking["rider_location"]
        if location is None:
            return (
                f"Your order is {order.status.value}; a rider is assigned, "
                "but their latest location is unavailable."
            )
        answer = (
            f"Your order is {order.status.value}; the rider's latest reported "
            f"location is latitude {location['lat']}, longitude {location['lng']}."
        )
        eta_seconds = tracking["eta_seconds"]
        if eta_seconds is not None:
            answer += f" The estimated delivery time is about {max(1, round(eta_seconds / 60))} minutes."
        return answer

    reason = tool.result["delay_reason"]
    return (
        f"Current operational delay classification: {reason}. "
        "The system does not store a delivery deadline, so it cannot confirm whether the order is late."
    )


@router.post("/ask")
def ask_support(
    body: SupportRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    order = db.get(Order, body.order_id)
    if order is None:
        raise HTTPException(status_code=404, detail="Order not found")
    permitted = (
        (user.role == UserRole.CUSTOMER and user.id == order.customer_id)
        or (user.role == UserRole.RESTAURANT and user.id == order.restaurant_id)
        or (user.role == UserRole.RIDER and user.id == order.rider_id)
    )
    if not permitted:
        raise HTTPException(status_code=403, detail="Not authorized to ask about this order")

    tracking_cache: dict | None = None

    def get_tracking() -> dict:
        nonlocal tracking_cache
        if tracking_cache is None:
            tracking_cache = snapshot(db, order)
        return tracking_cache

    def read_status(_intent: str) -> dict:
        return {
            "status": order.status.value,
            "recorded_statuses": sorted(status.value for status in load_recorded_statuses(db, order)),
        }

    def read_tracking(_intent: str) -> dict:
        return get_tracking()

    def read_delay(_intent: str) -> dict:
        return {"delay_reason": classify_delay(order), "can_confirm_late": False}

    tool: SupportToolResult | None = None
    try:
        tool_results = execute_support_tools(
            body.question,
            {
                "get_order_status": read_status,
                "get_fresh_rider_tracking": read_tracking,
                "get_delay_reason": read_delay,
            },
        )
        tool = tool_results[0]
    except OllamaUnavailable:
        logger.info("Using deterministic customer-support fallback for order %s", order.id)

    tracking = (
        tool.result
        if tool is not None and tool.name == "get_fresh_rider_tracking"
        else get_tracking()
    )
    recorded_statuses = (
        {OrderStatus(status) for status in tool.result["recorded_statuses"]}
        if tool is not None and tool.name == "get_order_status"
        else load_recorded_statuses(db, order)
    )
    answer = (
        answer_from_tool(order, tool, tracking, recorded_statuses)
        if tool is not None
        else answer_question(order, body.question, tracking, recorded_statuses)
    )
    terminal = order.status in {OrderStatus.DELIVERED, OrderStatus.CANCELLED}
    return {
        "order_id": order.id,
        "status": order.status.value,
        "answer": answer,
        "delay_reason": (
            tool.result["delay_reason"]
            if tool is not None and tool.name == "get_delay_reason"
            else classify_delay(order)
        ),
        "rider_location": None if terminal else tracking["rider_location"],
        "eta_seconds": tracking["eta_seconds"],
    }
