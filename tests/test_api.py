import hashlib
import hmac
import json
import os
import time
from datetime import datetime, timedelta, timezone

os.environ["DATABASE_URL"] = "sqlite+pysqlite:///:memory:"

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.entities import (
    DispatchOffer,
    DispatchOutbox,
    Order,
    OrderStatus,
    OrderStatusHistory,
    PaymentEvent,
    Restaurant,
    Rider,
    User,
    UserRole,
)
from app.utils.security import hash_password


engine = create_engine(
    "sqlite://",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestingSessionLocal = sessionmaker(bind=engine, expire_on_commit=False)
Base.metadata.create_all(bind=engine)


def override_db():
    db = TestingSessionLocal()
    try:
        yield db
    finally:
        db.close()


app.dependency_overrides[get_db] = override_db
client = TestClient(app)


class FakeRedis:
    def __init__(self):
        self.locations = {}
        self.hashes = {}
        self.expirations = {}
        self.published = []

    def geoadd(self, key, values):
        lng, lat, member = values
        self.locations[member] = (float(lat), float(lng))

    def geosearch(self, key, *, longitude, latitude, radius, unit, sort):
        from app.services.eta import haversine_km

        matches = []
        for member, (lat, lng) in self.locations.items():
            distance = haversine_km(latitude, longitude, lat, lng)
            if distance <= radius:
                matches.append((distance, member))
        return [member for _, member in sorted(matches)]

    def hset(self, key, mapping):
        self.hashes[key] = {name: str(value) for name, value in mapping.items()}

    def hgetall(self, key):
        return self.hashes.get(key, {})

    def expire(self, key, seconds):
        self.expirations[key] = seconds
        return True

    def publish(self, channel, message):
        self.published.append((channel, message))


@pytest.fixture
def fake_redis(monkeypatch):
    redis = FakeRedis()
    monkeypatch.setattr(settings, "ollama_url", "http://127.0.0.1:1")
    monkeypatch.setattr("app.services.location.redis_client", lambda: redis)
    monkeypatch.setattr("app.services.dispatch.redis_client", lambda: redis)
    monkeypatch.setattr("app.services.tracking.redis_client", lambda: redis)
    monkeypatch.setattr("app.routes.evaluation.redis_client", lambda: redis)
    monkeypatch.setattr("app.routes.tracking.SessionLocal", TestingSessionLocal)
    return redis


def add_user(user_id: str, role: UserRole) -> User:
    with TestingSessionLocal() as db:
        user = db.get(User, user_id)
        if user is None:
            user = User(id=user_id, role=role, password_hash=hash_password("test-password-value"))
            db.add(user)
            db.commit()
        elif user.password_hash is None:
            user.password_hash = hash_password("test-password-value")
            db.commit()
        return user


def auth(role: str, user_id: str) -> dict[str, str]:
    add_user(user_id, UserRole(role))
    response = client.post("/api/auth/token", json={"user_id": user_id, "password": "test-password-value"})
    assert response.status_code == 200
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def seed_restaurant(restaurant_id="restaurant-test", lat=13.0827, lng=80.2707):
    add_user(restaurant_id, UserRole.RESTAURANT)
    with TestingSessionLocal() as db:
        if db.get(Restaurant, restaurant_id) is None:
            db.add(Restaurant(id=restaurant_id, lat=lat, lng=lng))
            db.commit()


def seed_order(
    order_id="order-test",
    status=OrderStatus.PLACED,
    customer_id="customer-test",
    restaurant_id="restaurant-test",
    rider_id=None,
    paid=False,
    total=250,
):
    add_user(customer_id, UserRole.CUSTOMER)
    seed_restaurant(restaurant_id)
    if rider_id:
        add_user(rider_id, UserRole.RIDER)
        with TestingSessionLocal() as db:
            if db.get(Rider, rider_id) is None:
                db.add(Rider(id=rider_id, capacity=2, online=True, last_seen=datetime.now(timezone.utc)))
                db.commit()
    with TestingSessionLocal() as db:
        order = db.get(Order, order_id)
        if order is None:
            order = Order(
                id=order_id, customer_id=customer_id, restaurant_id=restaurant_id,
                rider_id=rider_id, status=status, total=total, paid=paid,
                delivery_lat=13.09, delivery_lng=80.28, items={"items": []},
            )
            db.add(order)
            db.add(OrderStatusHistory(order_id=order_id, from_status=None, to_status=status))
            db.commit()
        return order_id


def create_order_request(
    headers, idempotency_key="order-key", restaurant_id="restaurant-test", delivery_lat=13.09,
):
    return client.post(
        "/api/orders",
        headers={**headers, "Idempotency-Key": idempotency_key},
        json={
            "restaurant_id": restaurant_id,
            "delivery_lat": delivery_lat,
            "delivery_lng": 80.28,
            "items": [{"name": "Meal", "price": 250, "quantity": 1}],
        },
    )


def signed_webhook(payload: bytes, timestamp: int | None = None, secret: str | None = None):
    timestamp = int(time.time()) if timestamp is None else timestamp
    secret = settings.webhook_secret if secret is None else secret
    digest = hmac.new(secret.encode(), str(timestamp).encode() + b"." + payload, hashlib.sha256).hexdigest()
    return {"X-Signature": f"t={timestamp},v1={digest}"}


def webhook(event_id, order_id="order-test", amount=250, timestamp=None, secret=None):
    payload = json.dumps({
        "id": event_id,
        "type": "payment.succeeded",
        "data": {"order_id": order_id, "amount": amount},
    }, separators=(",", ":")).encode()
    response = client.post(
        "/api/payments/webhook",
        content=payload,
        headers={
            **signed_webhook(payload, timestamp, secret),
            "Content-Type": "application/json",
        },
    )
    return response


def test_docs_health_and_required_routes_are_registered():
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/docs").status_code == 200
    paths = client.get("/openapi.json").json()["paths"]
    required = {
        "/api/orders", "/api/orders/{order_id}/status", "/api/orders/{order_id}",
        "/api/orders/{order_id}/track", "/api/riders/{rider_id}/location",
        "/api/riders/{rider_id}/offers", "/api/riders/{rider_id}/offers/{offer_id}/accept",
        "/api/payments/webhook", "/api/support/ask", "/api/eval/actors",
    }
    assert required <= paths.keys()
    payment_schema = paths["/api/payments/webhook"]["post"]["requestBody"]["content"]["application/json"]["schema"]
    assert payment_schema["$ref"].endswith("/PaymentWebhookRequest")


def test_authentication_does_not_allow_role_escalation():
    assert client.post(
        "/api/auth/token", json={"user_id": "invented-user", "password": "wrong-password-value"},
    ).status_code == 401
    add_user("restaurant-auth", UserRole.RESTAURANT)
    token = client.post(
        "/api/auth/token",
        json={"user_id": "restaurant-auth", "password": "test-password-value", "role": "rider"},
    )
    assert token.status_code == 200
    from jose import jwt
    assert jwt.get_unverified_claims(token.json()["access_token"])["role"] == "restaurant"
    assert client.post(
        "/api/auth/token", json={"user_id": "restaurant-auth", "password": "incorrect-password"},
    ).status_code == 401


def test_customer_registration_is_password_protected():
    registration = client.post(
        "/api/auth/register",
        json={"user_id": "new-customer", "password": "correct-horse-battery"},
    )
    assert registration.status_code == 201
    assert registration.json() == {"id": "new-customer", "role": "customer"}
    assert client.post(
        "/api/auth/token", json={"user_id": "new-customer", "password": "wrong-password-here"},
    ).status_code == 401
    token = client.post(
        "/api/auth/token", json={"user_id": "new-customer", "password": "correct-horse-battery"},
    )
    assert token.status_code == 200


def test_order_idempotency_is_atomic_and_scoped_per_customer():
    seed_restaurant()
    customer_one = auth("customer", "customer-one")
    customer_two = auth("customer", "customer-two")
    first = create_order_request(customer_one, "same-key")
    duplicate = create_order_request(customer_one, "same-key")
    mismatched_payload = create_order_request(customer_one, "same-key", delivery_lat=13.091)
    other_customer = create_order_request(customer_two, "same-key")
    assert first.status_code == 200
    assert duplicate.json() == first.json()
    assert mismatched_payload.status_code == 409
    assert other_customer.status_code == 200
    assert other_customer.json()["id"] != first.json()["id"]
    details = client.get(f"/api/orders/{first.json()['id']}", headers=customer_one)
    assert details.status_code == 200
    assert details.json()["status"] == "PLACED"
    assert details.json()["total"] == 250
    assert client.get(f"/api/orders/{first.json()['id']}", headers=customer_two).status_code == 403
    with TestingSessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(Order).where(Order.customer_id == "customer-one")) == 1


def test_order_validation_requires_key_and_rejects_invalid_input():
    seed_restaurant()
    headers = auth("customer", "customer-validation")
    valid_body = {
        "restaurant_id": "restaurant-test",
        "delivery_lat": 13.09,
        "delivery_lng": 80.28,
        "items": [{"price": 250, "quantity": 1}],
    }
    assert client.post("/api/orders", headers=headers, json=valid_body).status_code == 400
    invalid = {**valid_body, "delivery_lat": "NaN"}
    assert client.post(
        "/api/orders", headers={**headers, "Idempotency-Key": "nan"},
        content=json.dumps(invalid), 
    ).status_code == 422
    mismatched_total = {**valid_body, "total": 999}
    assert client.post(
        "/api/orders", headers={**headers, "Idempotency-Key": "mismatch"}, json=mismatched_total,
    ).status_code == 422
    assert client.post(
        "/api/orders",
        headers={**headers, "Idempotency-Key": "missing-rest"},
        json={**valid_body, "restaurant_id": "not-found"},
    ).status_code == 404


def test_order_state_machine_enforces_roles_payment_and_history(monkeypatch):
    seed_order("state-order", OrderStatus.PLACED, restaurant_id="state-restaurant", paid=False)
    customer = auth("customer", "customer-test")
    restaurant = auth("restaurant", "state-restaurant")
    wrong_restaurant = auth("restaurant", "wrong-restaurant")
    assert client.post(
        "/api/orders/state-order/status", headers=restaurant, json={"status": "ACCEPTED"},
    ).status_code == 402
    assert client.post(
        "/api/orders/state-order/status", headers=customer, json={"status": "ACCEPTED"},
    ).status_code == 403
    assert webhook("state-payment", order_id="state-order").status_code == 200
    assert client.post(
        "/api/orders/state-order/status", headers=restaurant, json={"status": "ACCEPTED"},
    ).status_code == 200
    assert client.post(
        "/api/orders/state-order/status", headers=wrong_restaurant, json={"status": "READY"},
    ).status_code == 403

    def unavailable_broker(_order_id):
        raise ConnectionError("simulated broker outage")

    monkeypatch.setattr("app.routes.orders.dispatch_order_ready.delay", unavailable_broker)
    assert client.post(
        "/api/orders/state-order/status", headers=restaurant, json={"status": "READY"},
    ).status_code == 200
    assert client.post(
        "/api/orders/state-order/status", headers=restaurant, json={"status": "READY"},
    ).status_code == 409
    with TestingSessionLocal() as db:
        history = db.scalars(
            select(OrderStatusHistory).where(OrderStatusHistory.order_id == "state-order")
        ).all()
        assert [item.to_status for item in history] == [
            OrderStatus.PLACED, OrderStatus.ACCEPTED, OrderStatus.READY,
        ]
        outbox = db.scalar(select(DispatchOutbox).where(DispatchOutbox.order_id == "state-order"))
        assert outbox is not None and outbox.published_at is None

    from types import SimpleNamespace
    from app.workers import dispatch_worker

    monkeypatch.setattr(dispatch_worker, "SessionLocal", TestingSessionLocal)
    monkeypatch.setattr(
        dispatch_worker.dispatch_order_ready,
        "apply_async",
        lambda args: SimpleNamespace(id="recovered-task-id"),
    )
    assert dispatch_worker.publish_pending_dispatch.run() == 1
    with TestingSessionLocal() as db:
        outbox = db.scalar(select(DispatchOutbox).where(DispatchOutbox.order_id == "state-order"))
        assert outbox.published_at is not None
        assert outbox.task_id == "recovered-task-id"


def test_cancellation_permissions_and_pickup_cutoff():
    seed_order("cancel-before-pickup", OrderStatus.PLACED, customer_id="cancel-customer")
    seed_order(
        "cancel-after-pickup", OrderStatus.PICKED_UP,
        customer_id="cancel-customer", rider_id="cancel-rider",
    )
    customer = auth("customer", "cancel-customer")
    outsider = auth("customer", "cancel-outsider")
    rider = auth("rider", "cancel-rider")
    assert client.post(
        "/api/orders/cancel-before-pickup/status",
        headers=outsider, json={"status": "CANCELLED"},
    ).status_code == 403
    assert client.post(
        "/api/orders/cancel-before-pickup/status",
        headers=customer, json={"status": "CANCELLED"},
    ).status_code == 200
    assert client.post(
        "/api/orders/cancel-after-pickup/status",
        headers=customer, json={"status": "CANCELLED"},
    ).status_code == 409
    assert client.post(
        "/api/orders/cancel-after-pickup/status",
        headers=rider, json={"status": "CANCELLED"},
    ).status_code == 403


def test_payment_signature_replay_staleness_and_amount_checks():
    seed_order()
    assert webhook("payment-valid").json() == {"processed": True}
    assert webhook("payment-valid").json() == {"processed": False}
    with TestingSessionLocal() as db:
        order = db.get(Order, "order-test")
        assert order.paid is True
        assert order.status == OrderStatus.PLACED
        assert db.get(PaymentEvent, "payment-valid") is not None
        assert db.scalar(
            select(func.count()).select_from(PaymentEvent).where(PaymentEvent.id == "payment-valid")
        ) == 1

    payload = b'{"id":"forged","type":"payment.succeeded","data":{"order_id":"order-test","amount":250}}'
    forged = client.post(
        "/api/payments/webhook", content=payload,
        headers={"X-Signature": signed_webhook(payload, secret="wrong-secret")["X-Signature"]},
    )
    assert forged.status_code == 401
    with TestingSessionLocal() as db:
        assert db.get(PaymentEvent, "forged") is None

    raw_body = b'{ "id": "raw-body-event", "type": "payment.succeeded", "data": { "order_id": "raw-body-order", "amount": 250 } }'
    seed_order("raw-body-order", total=250)
    signature = signed_webhook(raw_body)
    changed_body = raw_body.replace(b'"amount": 250', b'"amount": 251')
    assert client.post(
        "/api/payments/webhook",
        content=changed_body,
        headers={**signature, "Content-Type": "application/json"},
    ).status_code == 401
    with TestingSessionLocal() as db:
        assert db.get(Order, "raw-body-order").paid is False
        assert db.get(PaymentEvent, "raw-body-event") is None
    assert client.post(
        "/api/payments/webhook",
        content=raw_body,
        headers={**signature, "Content-Type": "application/json"},
    ).json() == {"processed": True}
    with TestingSessionLocal() as db:
        assert db.get(Order, "raw-body-order").paid is True
        assert db.get(PaymentEvent, "raw-body-event") is not None

    assert webhook("stale-event", timestamp=int(time.time()) - 1000).status_code == 400
    seed_order("unpaid-wrong-amount", total=250)
    assert webhook("wrong-amount", order_id="unpaid-wrong-amount", amount=251).status_code == 400
    assert webhook("missing-order", order_id="missing-order").status_code == 404
    with TestingSessionLocal() as db:
        assert db.get(PaymentEvent, "wrong-amount") is None
        assert db.get(Order, "unpaid-wrong-amount").paid is False


def test_dispatch_selects_nearest_online_rider_and_reserves_capacity(fake_redis):
    from app.services.dispatch import create_next_offer

    seed_order("dispatch-one", OrderStatus.READY, restaurant_id="dispatch-restaurant")
    for rider_id, lat, capacity in [
        ("near-offline", 13.0828, 2),
        ("far-online", 13.09, 2),
        ("nearest-online", 13.0829, 2),
    ]:
        add_user(rider_id, UserRole.RIDER)
        with TestingSessionLocal() as db:
            rider = Rider(
                id=rider_id, capacity=capacity, online=rider_id != "near-offline",
                lat=lat, lng=80.2707, last_seen=datetime.now(timezone.utc),
            )
            db.add(rider)
            db.commit()
        fake_redis.geoadd("riders:geo", (80.2707, lat, rider_id))

    with TestingSessionLocal() as db:
        offer = create_next_offer(db, "dispatch-one")
        assert offer is not None
        assert offer.rider_id == "nearest-online"
        expiry = offer.expires_at
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
        assert 29 <= (expiry - datetime.now(timezone.utc)).total_seconds() <= 30

    seed_order(
        "already-assigned-nearest", OrderStatus.READY,
        restaurant_id="dispatch-restaurant", rider_id="nearest-online",
    )
    seed_order("dispatch-two", OrderStatus.READY, restaurant_id="dispatch-restaurant")
    with TestingSessionLocal() as db:
        next_offer = create_next_offer(db, "dispatch-two")
        assert next_offer is not None
        assert next_offer.rider_id == "far-online"


def test_ready_transition_dispatches_offer_to_eligible_rider(fake_redis, monkeypatch):
    from types import SimpleNamespace
    from app.workers import dispatch_worker

    order_id = "ready-dispatch-flow"
    restaurant_id = "ready-dispatch-restaurant"
    rider_id = "ready-dispatch-rider"
    seed_order(order_id, OrderStatus.ACCEPTED, restaurant_id=restaurant_id, paid=True)
    add_user(rider_id, UserRole.RIDER)
    with TestingSessionLocal() as db:
        db.add(Rider(
            id=rider_id,
            capacity=1,
            online=True,
            lat=13.0827,
            lng=80.2707,
            last_seen=datetime.now(timezone.utc),
        ))
        db.commit()
    fake_redis.geoadd("riders:geo", (80.2707, 13.0827, rider_id))

    queued_orders = []

    def queue_dispatch(queued_order_id):
        queued_orders.append(queued_order_id)
        return SimpleNamespace(id="ready-dispatch-task")

    monkeypatch.setattr("app.routes.orders.dispatch_order_ready.delay", queue_dispatch)
    monkeypatch.setattr(dispatch_worker, "SessionLocal", TestingSessionLocal)
    monkeypatch.setattr(
        dispatch_worker.expire_offer,
        "apply_async",
        lambda args, countdown: SimpleNamespace(id="ready-expiration-task"),
    )

    ready = client.post(
        f"/api/orders/{order_id}/status",
        headers=auth("restaurant", restaurant_id),
        json={"status": "READY"},
    )
    assert ready.status_code == 200
    assert ready.json()["status"] == "READY"
    assert queued_orders == [order_id]

    offer_id = dispatch_worker.dispatch_order_ready.run(order_id)
    with TestingSessionLocal() as db:
        order = db.get(Order, order_id)
        offer = db.get(DispatchOffer, offer_id)
        outbox = db.scalar(select(DispatchOutbox).where(DispatchOutbox.order_id == order_id))
        assert order.status == OrderStatus.READY
        assert order.rider_id is None
        assert offer.rider_id == rider_id
        assert offer.accepted is False
        assert offer.expired is False
        expires_at = offer.expires_at
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        assert expires_at > datetime.now(timezone.utc)
        assert outbox.completed_at is not None

    rider_headers = auth("rider", rider_id)
    offers = client.get(f"/api/riders/{rider_id}/offers", headers=rider_headers)
    assert offers.status_code == 200
    assert offers.json()["offers"] == [{"offer_id": offer_id, "order_id": order_id}]


def test_expired_offer_advances_to_next_rider(fake_redis, monkeypatch):
    from types import SimpleNamespace
    from app.workers import dispatch_worker

    order_id = "dispatch-expired-fallback"
    restaurant_id = "dispatch-expired-restaurant"
    first_rider_id = "dispatch-expired-nearest"
    next_rider_id = "dispatch-expired-next"
    seed_order(order_id, OrderStatus.READY, restaurant_id=restaurant_id)

    for rider_id, lat in ((first_rider_id, 13.0827), (next_rider_id, 13.0837)):
        add_user(rider_id, UserRole.RIDER)
        with TestingSessionLocal() as db:
            db.add(Rider(
                id=rider_id,
                capacity=1,
                online=True,
                lat=lat,
                lng=80.2707,
                last_seen=datetime.now(timezone.utc),
            ))
            db.commit()
        fake_redis.geoadd("riders:geo", (80.2707, lat, rider_id))

    with TestingSessionLocal() as db:
        db.add(DispatchOffer(
            id="dispatch-expired-offer",
            order_id=order_id,
            rider_id=first_rider_id,
            expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
        ))
        db.commit()

    queued_orders = []
    monkeypatch.setattr(dispatch_worker, "SessionLocal", TestingSessionLocal)
    monkeypatch.setattr(
        dispatch_worker.dispatch_order_ready,
        "delay",
        lambda queued_order_id: queued_orders.append(queued_order_id)
        or SimpleNamespace(id="fallback-dispatch-task"),
    )
    monkeypatch.setattr(
        dispatch_worker.expire_offer,
        "apply_async",
        lambda args, countdown: SimpleNamespace(id="fallback-expiration-task"),
    )

    assert dispatch_worker.expire_offer.run("dispatch-expired-offer") == "expired"
    assert queued_orders == [order_id]
    offer_id = dispatch_worker.dispatch_order_ready.run(order_id)

    with TestingSessionLocal() as db:
        expired_offer = db.get(DispatchOffer, "dispatch-expired-offer")
        new_offer = db.get(DispatchOffer, offer_id)
        assert expired_offer.expired is True
        assert new_offer.rider_id == next_rider_id


def test_expired_offer_does_not_permanently_exclude_available_rider(fake_redis):
    from app.services.dispatch import create_next_offer

    order_id = "dispatch-retry-same-rider"
    rider_id = "dispatch-retry-rider"
    seed_order(order_id, OrderStatus.READY, restaurant_id="dispatch-retry-restaurant")
    add_user(rider_id, UserRole.RIDER)
    with TestingSessionLocal() as db:
        db.add(Rider(
            id=rider_id,
            capacity=1,
            online=True,
            lat=13.0827,
            lng=80.2707,
            last_seen=datetime.now(timezone.utc),
        ))
        db.commit()
    fake_redis.geoadd("riders:geo", (80.2707, 13.0827, rider_id))

    with TestingSessionLocal() as db:
        first_offer = create_next_offer(db, order_id)
        assert first_offer is not None
        first_offer_id = first_offer.id

    with TestingSessionLocal() as db:
        first_offer = db.get(DispatchOffer, first_offer_id)
        first_offer.expired = True
        db.commit()

    with TestingSessionLocal() as db:
        retry_offer = create_next_offer(db, order_id)
        assert retry_offer is not None
        assert retry_offer.id != first_offer_id
        assert retry_offer.rider_id == rider_id
        assert retry_offer.expired is False


def test_dispatch_ignores_stale_locations_and_capacity_full_riders(fake_redis):
    from app.services.dispatch import create_next_offer

    seed_order("dispatch-stale", OrderStatus.READY, restaurant_id="stale-restaurant")
    for rider_id, seen, active in [
        ("stale-rider", datetime.now(timezone.utc) - timedelta(seconds=61), False),
        ("full-rider", datetime.now(timezone.utc), True),
    ]:
        add_user(rider_id, UserRole.RIDER)
        with TestingSessionLocal() as db:
            db.add(Rider(id=rider_id, capacity=1, online=True, lat=13.0827, lng=80.2707, last_seen=seen))
            if active:
                seed_restaurant("active-restaurant")
                db.add(Order(
                    id="already-assigned", customer_id="customer-test",
                    restaurant_id="active-restaurant", rider_id=rider_id,
                    status=OrderStatus.READY, total=1, paid=True,
                    delivery_lat=13.1, delivery_lng=80.3,
                ))
            db.commit()
        fake_redis.geoadd("riders:geo", (80.2707, 13.0827, rider_id))

    with TestingSessionLocal() as db:
        assert create_next_offer(db, "dispatch-stale") is None


def test_location_updates_validate_coordinates_and_write_geo(fake_redis):
    headers = auth("rider", "location-rider")
    with TestingSessionLocal() as db:
        db.add(Rider(id="location-rider", capacity=1))
        db.commit()
    endpoint = "/api/riders/location-rider/location"
    assert client.post(endpoint, headers=headers, json={"lat": 13.08, "lng": 80.27}).status_code == 200
    assert fake_redis.locations["location-rider"] == (13.08, 80.27)
    assert fake_redis.hashes["rider:location-rider"]["lat"] == "13.08"
    assert fake_redis.expirations["rider:location-rider"] == settings.rider_stale_seconds
    with TestingSessionLocal() as db:
        rider = db.get(Rider, "location-rider")
        assert rider.online is True
        assert rider.last_seen is not None
        last_seen = rider.last_seen
        if last_seen.tzinfo is None:
            last_seen = last_seen.replace(tzinfo=timezone.utc)
        assert (datetime.now(timezone.utc) - last_seen).total_seconds() < 5
    assert fake_redis.published
    assert client.post(endpoint, headers=headers, json={"lat": 13.081, "lng": 80.271}).status_code == 200
    assert fake_redis.locations["location-rider"] == (13.081, 80.271)
    assert client.post(endpoint, headers=headers, json={"lat": 91, "lng": 80}).status_code == 422
    assert client.post(
        endpoint, headers=headers, content='{"lat":NaN,"lng":80}',
        ).status_code == 422


def test_stale_riders_are_marked_offline_and_can_recover(fake_redis, monkeypatch):
    from app.services.dispatch import create_next_offer
    from app.workers import rider_worker

    now = datetime.now(timezone.utc)
    stale_rider_id = "heartbeat-recovery-rider"
    fresh_rider_id = "heartbeat-fresh-rider"
    no_heartbeat_rider_id = "heartbeat-missing-rider"
    for rider_id in (stale_rider_id, fresh_rider_id, no_heartbeat_rider_id):
        add_user(rider_id, UserRole.RIDER)
    with TestingSessionLocal() as db:
        db.add_all([
            Rider(
                id=stale_rider_id,
                capacity=1,
                online=True,
                lat=13.0827,
                lng=80.2707,
                last_seen=now - timedelta(seconds=settings.rider_stale_seconds + 1),
            ),
            Rider(
                id=fresh_rider_id,
                capacity=1,
                online=True,
                last_seen=now - timedelta(seconds=settings.rider_stale_seconds // 2),
            ),
            Rider(id=no_heartbeat_rider_id, capacity=1, online=True, last_seen=None),
        ])
        db.commit()
    fake_redis.geoadd("riders:geo", (80.2707, 13.0827, stale_rider_id))

    monkeypatch.setattr(rider_worker, "SessionLocal", TestingSessionLocal)
    # This module shares one in-memory database across tests. The sweep can
    # also mark stale riders created by earlier tests, so assert that it
    # marked at least the two riders seeded above and verify those records.
    assert rider_worker.mark_stale_riders_offline.run() >= 2
    with TestingSessionLocal() as db:
        assert db.get(Rider, stale_rider_id).online is False
        assert db.get(Rider, fresh_rider_id).online is True
        assert db.get(Rider, no_heartbeat_rider_id).online is False
    assert stale_rider_id in fake_redis.locations

    seed_order("offline-rider-order", OrderStatus.READY, restaurant_id="offline-restaurant")
    with TestingSessionLocal() as db:
        assert create_next_offer(db, "offline-rider-order") is None

    headers = auth("rider", stale_rider_id)
    heartbeat = client.post(
        f"/api/riders/{stale_rider_id}/location",
        headers=headers,
        json={"lat": 13.0827, "lng": 80.2707},
    )
    assert heartbeat.status_code == 200
    with TestingSessionLocal() as db:
        rider = db.get(Rider, stale_rider_id)
        assert rider.online is True
        assert rider.last_seen is not None
        last_seen = rider.last_seen
        if last_seen.tzinfo is None:
            last_seen = last_seen.replace(tzinfo=timezone.utc)
        assert (datetime.now(timezone.utc) - last_seen).total_seconds() < 5

    seed_order("heartbeat-recovery-order", OrderStatus.READY, restaurant_id="heartbeat-restaurant")
    with TestingSessionLocal() as db:
        offer = create_next_offer(db, "heartbeat-recovery-order")
        assert offer is not None
        assert offer.rider_id == stale_rider_id


def test_redis_write_failure_does_not_mark_rider_online(monkeypatch):
    import redis

    rider_id = "heartbeat-redis-failure"
    headers = auth("rider", rider_id)
    with TestingSessionLocal() as db:
        db.add(Rider(id=rider_id, capacity=1, online=False))
        db.commit()

    class UnavailableRedis:
        def geoadd(self, *_args):
            raise redis.ConnectionError("simulated Redis outage")

    monkeypatch.setattr("app.services.location.redis_client", lambda: UnavailableRedis())
    response = client.post(
        f"/api/riders/{rider_id}/location",
        headers=headers,
        json={"lat": 13.08, "lng": 80.27},
    )
    assert response.status_code == 503
    with TestingSessionLocal() as db:
        rider = db.get(Rider, rider_id)
        assert rider.online is False
        assert rider.last_seen is None


def test_location_notification_failure_keeps_persisted_heartbeat(fake_redis, monkeypatch, caplog):
    import redis

    rider_id = "heartbeat-notification-failure"
    headers = auth("rider", rider_id)
    with TestingSessionLocal() as db:
        db.add(Rider(id=rider_id, capacity=1, online=False))
        db.commit()

    class NotificationUnavailable(FakeRedis):
        def publish(self, *_args):
            raise redis.ConnectionError("simulated Redis notification outage")

    notification_redis = NotificationUnavailable()
    monkeypatch.setattr("app.services.location.redis_client", lambda: notification_redis)
    response = client.post(
        f"/api/riders/{rider_id}/location",
        headers=headers,
        json={"lat": 13.08, "lng": 80.27},
    )
    assert response.status_code == 200
    assert "tracking notification failed" in caplog.text
    with TestingSessionLocal() as db:
        rider = db.get(Rider, rider_id)
        assert rider.online is True
        assert rider.last_seen is not None


def test_offer_acceptance_is_single_assignment_and_rejects_expiry(fake_redis):
    seed_order("accept-order", OrderStatus.READY, restaurant_id="accept-restaurant", paid=True)
    seed_order("expired-order", OrderStatus.READY, restaurant_id="accept-restaurant", paid=True)
    for rider_id in ("accept-rider-a", "accept-rider-b"):
        add_user(rider_id, UserRole.RIDER)
        with TestingSessionLocal() as db:
            db.add(Rider(id=rider_id, capacity=1, online=True, last_seen=datetime.now(timezone.utc)))
            db.commit()
    with TestingSessionLocal() as db:
        first = DispatchOffer(
            id="offer-a", order_id="accept-order", rider_id="accept-rider-a",
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=30),
        )
        second = DispatchOffer(
            id="offer-b", order_id="accept-order", rider_id="accept-rider-b",
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=30),
            expired=True,
        )
        expired = DispatchOffer(
            id="offer-expired", order_id="expired-order", rider_id="accept-rider-b",
            expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
        )
        db.add_all([first, second, expired])
        db.commit()

    headers_a = auth("rider", "accept-rider-a")
    accepted = client.post("/api/riders/accept-rider-a/offers/offer-a/accept", headers=headers_a)
    assert accepted.status_code == 200
    assert accepted.json() == {
        "id": "accept-order",
        "status": "READY",
        "rider_id": "accept-rider-a",
    }
    headers_b = auth("rider", "accept-rider-b")
    assert client.post("/api/riders/accept-rider-b/offers/offer-b/accept", headers=headers_b).status_code == 409
    assert client.post("/api/riders/accept-rider-b/offers/offer-expired/accept", headers=headers_b).status_code == 410
    restaurant_headers = auth("restaurant", "accept-restaurant")
    assert client.post(
        "/api/orders/accept-order/status",
        headers=restaurant_headers,
        json={"status": "PICKED_UP"},
    ).status_code == 403
    assert client.post(
        "/api/orders/accept-order/status",
        headers=headers_b,
        json={"status": "PICKED_UP"},
    ).status_code == 403

    picked_up = client.post(
        "/api/orders/accept-order/status",
        headers=headers_a,
        json={"status": "PICKED_UP"},
    )
    assert picked_up.status_code == 200
    assert picked_up.json()["status"] == "PICKED_UP"
    delivered = client.post(
        "/api/orders/accept-order/status",
        headers=headers_a,
        json={"status": "DELIVERED"},
    )
    assert delivered.status_code == 200
    assert delivered.json()["status"] == "DELIVERED"
    assert client.post(
        "/api/orders/accept-order/status",
        headers=headers_a,
        json={"status": "PICKED_UP"},
    ).status_code == 409

    with TestingSessionLocal() as db:
        order = db.get(Order, "accept-order")
        assert order.rider_id == "accept-rider-a"
        assert order.status == OrderStatus.DELIVERED
        history = db.scalars(
            select(OrderStatusHistory)
            .where(OrderStatusHistory.order_id == "accept-order")
            .order_by(OrderStatusHistory.id)
        ).all()
        assert [entry.to_status for entry in history] == [
            OrderStatus.READY,
            OrderStatus.PICKED_UP,
            OrderStatus.DELIVERED,
        ]
        assert db.get(DispatchOffer, "offer-a").accepted is True


def test_offers_contract_has_exact_fields():
    rider_headers = auth("rider", "offers-rider")
    with TestingSessionLocal() as db:
        db.add(Rider(id="offers-rider", capacity=1, online=True))
        db.add(DispatchOffer(
            id="visible-offer", order_id=seed_order("offers-order", OrderStatus.READY),
            rider_id="offers-rider", expires_at=datetime.now(timezone.utc) + timedelta(seconds=30),
        ))
        db.commit()
    result = client.get("/api/riders/offers-rider/offers", headers=rider_headers)
    assert result.status_code == 200
    assert result.json() == {"offers": [{"offer_id": "visible-offer", "order_id": "offers-order"}]}


def test_sse_and_support_use_database_status_and_handle_missing_location(fake_redis):
    seed_order(
        "support-order", OrderStatus.DELIVERED,
        restaurant_id="support-restaurant", rider_id="support-rider",
    )
    seed_order("delay-order", OrderStatus.READY, restaurant_id="support-restaurant")
    customer_headers = auth("customer", "customer-test")
    track = client.get("/api/orders/support-order/track", headers=customer_headers)
    assert track.status_code == 200
    assert track.headers["content-type"].startswith("text/event-stream")
    assert track.headers["cache-control"] == "no-cache"
    openapi = client.get("/openapi.json").json()
    assert "text/event-stream" in openapi["paths"]["/api/orders/{order_id}/track"][
        "get"
    ]["responses"]["200"]["content"]
    assert "event: tracking" in track.text
    assert track.text.endswith("\n\n")
    event = json.loads(track.text.split("data: ", 1)[1].split("\n", 1)[0])
    assert event["status"] == "DELIVERED"
    assert event["rider_location"] is None

    answer = client.post(
        "/api/support/ask", headers=customer_headers,
        json={"order_id": "support-order", "question": "Where is my order?"},
    )
    assert answer.status_code == 200
    assert answer.json()["status"] == "DELIVERED"
    assert answer.json()["rider_location"] is None
    assert "delivered; live rider location is no longer available" in answer.json()["answer"]
    fake_redis.hset("rider:support-rider", mapping={"lat": 13.08, "lng": 80.27, "seen": "now"})
    location_track = client.get("/api/orders/support-order/track", headers=customer_headers)
    location_event = json.loads(location_track.text.split("data: ", 1)[1].split("\n", 1)[0])
    assert location_event["rider_location"] == {"lat": 13.08, "lng": 80.27}
    assert location_event["eta_seconds"] == 0
    assert client.post(
        "/api/support/ask", headers=customer_headers,
        json={"order_id": "does-not-exist", "question": "Where is it?"},
    ).status_code == 404
    delay_answer = client.post(
        "/api/support/ask", headers=customer_headers,
        json={"order_id": "delay-order", "question": "Why is it late?"},
    )
    assert delay_answer.status_code == 200
    assert delay_answer.json()["delay_reason"] == "Waiting for an available rider"
    outsider = auth("customer", "support-outsider")
    assert client.get("/api/orders/support-order/track", headers=outsider).status_code == 403


def test_support_answers_are_grounded_in_order_and_tracking_data(fake_redis):
    order_id = seed_order(
        "support-grounded-ready",
        OrderStatus.READY,
        rider_id="support-grounded-rider",
    )
    headers = auth("customer", "customer-test")
    fake_redis.hset(
        "rider:support-grounded-rider",
        mapping={"lat": 13.0812, "lng": 80.2713, "seen": "now"},
    )

    def ask(question, target_order_id=order_id):
        return client.post(
            "/api/support/ask",
            headers=headers,
            json={"order_id": target_order_id, "question": question},
        )

    status = ask("What is my current delivery status?")
    assert status.status_code == 200
    assert status.json()["status"] == "READY"
    assert status.json()["answer"] == "Your current order status is READY."

    accepted = ask("Has the restaurant accepted my order?")
    assert "Yes." in accepted.json()["answer"]
    not_picked_up = ask("Has my rider picked up my order?")
    assert "Not yet." in not_picked_up.json()["answer"]

    picked_up_id = seed_order(
        "support-grounded-picked-up",
        OrderStatus.PICKED_UP,
        rider_id="support-picked-up-rider",
    )
    picked_up = ask("Has my rider picked up my order?", picked_up_id)
    assert "Yes." in picked_up.json()["answer"]

    where = ask("Where is my order?")
    assert where.json()["rider_location"] == {"lat": 13.0812, "lng": 80.2713}
    assert where.json()["eta_seconds"] is not None
    assert "latitude 13.0812, longitude 80.2713" in where.json()["answer"]

    fake_redis.hashes.pop("rider:support-grounded-rider")
    unavailable = ask("Where is my order?")
    assert unavailable.json()["rider_location"] is None
    assert unavailable.json()["eta_seconds"] is None
    assert "location is unavailable" in unavailable.json()["answer"]

    unassigned_id = seed_order("support-grounded-unassigned", OrderStatus.PLACED)
    eta = ask("What is my ETA?", unassigned_id)
    assert eta.json()["eta_seconds"] is None
    assert "ETA is currently unavailable" in eta.json()["answer"]


def test_support_validates_input_and_restricts_order_access(fake_redis):
    order_id = seed_order("support-private-order")
    customer_headers = auth("customer", "customer-test")
    outsider_headers = auth("customer", "support-private-outsider")
    payload = {"order_id": order_id, "question": "What is my order status?"}

    assert client.post("/api/support/ask", json=payload).status_code == 401
    assert client.post(
        "/api/support/ask", headers=outsider_headers, json=payload
    ).status_code == 403
    assert client.post(
        "/api/support/ask",
        headers=customer_headers,
        json={"order_id": "missing-support-order", "question": "status"},
    ).status_code == 404
    assert client.post(
        "/api/support/ask",
        headers=customer_headers,
        json={"order_id": " ", "question": "status"},
    ).status_code == 422
    assert client.post(
        "/api/support/ask",
        headers=customer_headers,
        json={"order_id": order_id, "question": "   "},
    ).status_code == 422
    assert client.post(
        "/api/support/ask",
        headers=customer_headers,
        json={"order_id": order_id},
    ).status_code == 422


def test_support_authorization_precedes_ollama_and_tool_execution(fake_redis, monkeypatch):
    import httpx
    from app.services import ollama_support

    order_id = seed_order("support-ollama-private-order")
    outsider_headers = auth("customer", "support-ollama-outsider")
    ollama_calls = []

    def ollama_post(*_args, **_kwargs):
        ollama_calls.append(True)
        raise httpx.ConnectError("Ollama should not be called")

    monkeypatch.setattr(ollama_support.httpx, "post", ollama_post)
    response = client.post(
        "/api/support/ask",
        headers=outsider_headers,
        json={"order_id": order_id, "question": "Where is my order?"},
    )

    assert response.status_code == 403
    assert ollama_calls == []


@pytest.mark.parametrize(
    ("tool_name", "intent", "question", "expected_answer"),
    [
        (
            "get_order_status",
            "current_status",
            "What stage has my order reached?",
            "Your current order status is READY.",
        ),
        (
            "get_fresh_rider_tracking",
            "rider_location",
            "Can you tell me where my delivery is?",
            "latitude 13.0812, longitude 80.2713",
        ),
        (
            "get_delay_reason",
            "delay_reason",
            "What is holding up my delivery?",
            "Waiting for an available rider",
        ),
    ],
)
def test_support_executes_allowlisted_ollama_tools_with_grounded_data(
    fake_redis, monkeypatch, tool_name, intent, question, expected_answer
):
    import httpx
    import json as json_module
    from app.services import ollama_support

    rider_id = "support-ollama-rider" if tool_name == "get_fresh_rider_tracking" else None
    order_id = seed_order(
        f"support-ollama-{intent}",
        OrderStatus.READY,
        rider_id=rider_id,
    )
    if rider_id:
        fake_redis.hset(
            f"rider:{rider_id}",
            mapping={"lat": 13.0812, "lng": 80.2713, "seen": "now"},
        )
    request_payloads = []

    def ollama_post(url, *, json, timeout):
        request_payloads.append(json)
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={
                "message": {
                    "content": json_module.dumps({
                        "tool_call": f"{tool_name}:{intent}",
                    })
                }
            },
        )

    monkeypatch.setattr(ollama_support.httpx, "post", ollama_post)
    response = client.post(
        "/api/support/ask",
        headers=auth("customer", "customer-test"),
        json={"order_id": order_id, "question": question},
    )

    assert response.status_code == 200
    assert expected_answer in response.json()["answer"]
    assert response.json()["status"] == "READY"
    assert request_payloads[0]["model"] == settings.ollama_model
    assert {
        "get_order_status:current_status",
        "get_fresh_rider_tracking:rider_location",
        "get_delay_reason:delay_reason",
    }.issubset(set(request_payloads[0]["format"]["properties"]["tool_call"]["enum"]))
    assert "order_id" not in request_payloads[0]["messages"][1]["content"]


def test_support_uses_deterministic_fallback_when_ollama_is_unavailable(
    fake_redis, monkeypatch
):
    import httpx
    from app.services import ollama_support

    order_id = seed_order("support-ollama-fallback", OrderStatus.READY)

    def unavailable(*_args, **_kwargs):
        raise httpx.ConnectError("Ollama is offline")

    monkeypatch.setattr(ollama_support.httpx, "post", unavailable)
    response = client.post(
        "/api/support/ask",
        headers=auth("customer", "customer-test"),
        json={"order_id": order_id, "question": "What is my current delivery status?"},
    )

    assert response.status_code == 200
    assert response.json()["answer"] == "Your current order status is READY."
    assert response.json()["status"] == "READY"


def test_support_classifies_delay_and_handles_cancelled_or_delivered_orders(fake_redis):
    headers = auth("customer", "customer-test")
    late_id = seed_order("support-late-ready", OrderStatus.READY)
    late = client.post(
        "/api/support/ask",
        headers=headers,
        json={"order_id": late_id, "question": "Why is my order late?"},
    )
    assert late.json()["delay_reason"] == "Waiting for an available rider"
    assert "Current operational delay classification" in late.json()["answer"]
    assert "cannot confirm whether the order is late" in late.json()["answer"]

    with TestingSessionLocal() as db:
        db.get(Order, late_id).delay_reason = "Private manager escalation notes"
        db.commit()
    private_reason = client.post(
        "/api/support/ask",
        headers=headers,
        json={"order_id": late_id, "question": "Why is my order delayed?"},
    )
    assert private_reason.json()["delay_reason"] == "An operational delay has been recorded"
    assert "Private manager escalation notes" not in private_reason.text

    cancelled_id = seed_order("support-cancelled", OrderStatus.CANCELLED)
    with TestingSessionLocal() as db:
        db.add(
            OrderStatusHistory(
                order_id=cancelled_id,
                from_status=OrderStatus.PLACED,
                to_status=OrderStatus.ACCEPTED,
            )
        )
        db.commit()
    cancelled = client.post(
        "/api/support/ask",
        headers=headers,
        json={"order_id": cancelled_id, "question": "Was the restaurant accepted?"},
    )
    assert cancelled.json()["status"] == "CANCELLED"
    assert "accepted the order before it was cancelled" in cancelled.json()["answer"]
    assert cancelled.json()["rider_location"] is None
    assert cancelled.json()["eta_seconds"] is None

    delivered_id = seed_order(
        "support-delivered",
        OrderStatus.DELIVERED,
        rider_id="support-delivered-rider",
    )
    fake_redis.hset(
        "rider:support-delivered-rider",
        mapping={"lat": 13.08, "lng": 80.27, "seen": "now"},
    )
    delivered = client.post(
        "/api/support/ask",
        headers=headers,
        json={"order_id": delivered_id, "question": "Where is my order?"},
    )
    assert delivered.json()["status"] == "DELIVERED"
    assert "order has been delivered" in delivered.json()["answer"]
    assert delivered.json()["rider_location"] is None
    assert delivered.json()["eta_seconds"] == 0


def test_tracking_stream_emits_status_changes_and_disconnects_cleanly(fake_redis, monkeypatch):
    import asyncio
    from app.routes.tracking import track_order

    order_id = seed_order("tracking-status-stream", OrderStatus.PLACED)
    customer_id = "customer-test"
    monkeypatch.setattr("app.routes.tracking.TRACKING_POLL_SECONDS", 0)

    class ConnectedRequest:
        async def is_disconnected(self):
            return False

    with TestingSessionLocal() as db:
        user = db.get(User, customer_id)
        response = asyncio.run(track_order(order_id, ConnectedRequest(), db, user))

    async def read_status_changes():
        stream = response.body_iterator
        first = await anext(stream)
        with TestingSessionLocal() as db:
            order = db.get(Order, order_id)
            order.status = OrderStatus.ACCEPTED
            db.commit()
        second = await anext(stream)
        await stream.aclose()
        return first, second

    first, second = asyncio.run(read_status_changes())
    assert first.startswith("event: tracking\ndata: ")
    assert first.endswith("\n\n")
    assert json.loads(first.split("data: ", 1)[1])["status"] == "PLACED"
    assert json.loads(second.split("data: ", 1)[1])["status"] == "ACCEPTED"

    order_id = seed_order("tracking-disconnect", OrderStatus.PLACED)

    class DisconnectAfterOneEvent:
        def __init__(self):
            self.checks = 0

        async def is_disconnected(self):
            self.checks += 1
            return self.checks > 1

    disconnected_request = DisconnectAfterOneEvent()
    with TestingSessionLocal() as db:
        user = db.get(User, customer_id)
        disconnect_response = asyncio.run(
            track_order(order_id, disconnected_request, db, user)
        )

    async def read_until_disconnect():
        stream = disconnect_response.body_iterator
        initial_event = await anext(stream)
        with pytest.raises(StopAsyncIteration):
            await anext(stream)
        return initial_event

    assert "event: tracking" in asyncio.run(read_until_disconnect())
    assert disconnected_request.checks == 2


def test_tracking_uses_fresh_redis_location_for_eta_and_handles_missing_data(fake_redis):
    import asyncio
    from app.routes.tracking import track_order
    from app.services.eta import estimate_eta_seconds
    from app.services.tracking import snapshot

    order_id = seed_order(
        "tracking-eta-order",
        OrderStatus.READY,
        rider_id="tracking-eta-rider",
    )
    rider_location = {"lat": 13.0812, "lng": 80.2713}
    fake_redis.hset(
        "rider:tracking-eta-rider",
        mapping={**rider_location, "seen": datetime.now(timezone.utc).isoformat()},
    )
    class ConnectedRequest:
        async def is_disconnected(self):
            return False

    with TestingSessionLocal() as db:
        order = db.get(Order, order_id)
        result = snapshot(db, order)
        expected_eta = estimate_eta_seconds(
            rider_location["lat"],
            rider_location["lng"],
            order.delivery_lat,
            order.delivery_lng,
        )
        assert result["rider_location"] == rider_location
        assert result["eta_seconds"] == expected_eta
        user = db.get(User, "customer-test")
        response = asyncio.run(track_order(order_id, ConnectedRequest(), db, user))

    async def read_first_event():
        stream = response.body_iterator
        frame = await anext(stream)
        await stream.aclose()
        return frame

    event_frame = asyncio.run(read_first_event())
    event_data = json.loads(event_frame.split("data: ", 1)[1])
    assert event_data["rider_location"] == rider_location
    assert event_data["eta_seconds"] == expected_eta

    with TestingSessionLocal() as db:
        order = db.get(Order, order_id)
        fake_redis.hashes.pop("rider:tracking-eta-rider")
        missing_location = snapshot(db, order)
        assert missing_location["rider_location"] is None
        assert missing_location["eta_seconds"] is None

        fake_redis.hset(
            "rider:tracking-eta-rider",
            mapping={**rider_location, "seen": datetime.now(timezone.utc).isoformat()},
        )
        rider = db.get(Rider, "tracking-eta-rider")
        rider.online = False
        db.commit()
        stale_location = snapshot(db, order)
        assert stale_location["rider_location"] is None
        assert stale_location["eta_seconds"] is None


def test_tracking_access_for_restaurant_and_assigned_rider(fake_redis):
    order_id = seed_order(
        "tracking-role-order",
        OrderStatus.DELIVERED,
        customer_id="tracking-customer",
        restaurant_id="tracking-restaurant",
        rider_id="tracking-rider",
    )
    endpoint = f"/api/orders/{order_id}/track"
    assert client.get(endpoint, headers=auth("restaurant", "tracking-restaurant")).status_code == 200
    assert client.get(endpoint, headers=auth("rider", "tracking-rider")).status_code == 200
    assert client.get(endpoint, headers=auth("rider", "tracking-other-rider")).status_code == 403
    assert client.get(endpoint, headers=auth("restaurant", "tracking-other-restaurant")).status_code == 403


def test_multiple_tracking_streams_receive_independent_events(fake_redis):
    import asyncio
    from app.routes.tracking import track_order

    order_id = seed_order("tracking-multiple-clients", OrderStatus.DELIVERED)

    class ConnectedRequest:
        async def is_disconnected(self):
            return False

    responses = []
    for _ in range(2):
        with TestingSessionLocal() as db:
            user = db.get(User, "customer-test")
            responses.append(
                asyncio.run(track_order(order_id, ConnectedRequest(), db, user))
            )

    async def read_each_stream():
        streams = [response.body_iterator for response in responses]
        first = await anext(streams[0])
        second = await anext(streams[1])
        for stream in streams:
            await stream.aclose()
        return first, second

    first, second = asyncio.run(read_each_stream())
    assert first == second
    assert json.loads(first.split("data: ", 1)[1])["status"] == "DELIVERED"


def test_eval_actor_contract_and_webhook_default_secret(fake_redis, monkeypatch):
    monkeypatch.setattr(settings, "enable_eval_endpoints", True)
    actor_request = {
        "riders": 2, "restaurants": 1, "customers": 1,
        "near": {"lat": 13.0827, "lng": 80.2707}, "rider_capacity": 2,
    }
    response = client.post("/api/eval/actors", json=actor_request)
    assert response.status_code == 200
    payload = response.json()
    assert set(payload) == {"riders", "restaurants", "customers"}
    assert set(payload["riders"][0]) == {"id", "token", "capacity"}
    assert set(payload["restaurants"][0]) == {"id", "token"}
    assert set(payload["customers"][0]) == {"id", "token"}
    assert payload["riders"][0]["capacity"] == 2
    rider = payload["riders"][0]
    assert fake_redis.locations["rider_1"] == pytest.approx((13.0727, 80.2607))
    assert fake_redis.locations["rider_2"] == pytest.approx((13.0737, 80.2617))
    assert float(fake_redis.hashes["rider:rider_1"]["lat"]) == pytest.approx(13.0727)
    with TestingSessionLocal() as db:
        for actor_id, role in (
            ("rider_1", UserRole.RIDER),
            ("rider_2", UserRole.RIDER),
            ("restaurant_1", UserRole.RESTAURANT),
            ("customer_1", UserRole.CUSTOMER),
        ):
            assert db.get(User, actor_id).role == role
        assert db.get(Rider, "rider_1") is not None
        assert db.get(Rider, "rider_2") is not None
        assert db.get(Restaurant, "restaurant_1") is not None

    actor_request["rider_capacity"] = 4
    actor_request["near"] = {"lat": 14.0, "lng": 81.0}
    repeated = client.post("/api/eval/actors", json=actor_request)
    assert repeated.status_code == 200
    assert [actor["capacity"] for actor in repeated.json()["riders"]] == [4, 4]
    assert fake_redis.locations["rider_1"] == pytest.approx((13.99, 80.99))
    with TestingSessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(User).where(User.id.in_(
            ["rider_1", "rider_2", "restaurant_1", "customer_1"],
        ))) == 4
        assert db.scalar(
            select(func.count()).select_from(Rider).where(Rider.id.in_(["rider_1", "rider_2"]))
        ) == 2
        assert db.scalar(
            select(func.count()).select_from(Restaurant).where(Restaurant.id == "restaurant_1")
        ) == 1
        assert db.get(Rider, "rider_1").capacity == 4

    add_user("restaurant_2", UserRole.CUSTOMER)
    role_conflict = client.post(
        "/api/eval/actors",
        json={**actor_request, "restaurants": 2},
    )
    assert role_conflict.status_code == 409
    with TestingSessionLocal() as db:
        assert db.get(User, "restaurant_2").role == UserRole.CUSTOMER
        assert db.get(Restaurant, "restaurant_2") is None

    assert client.get(
        f"/api/riders/{rider['id']}/offers",
        headers={"Authorization": f"Bearer {rider['token']}"},
    ).status_code == 200
    secret_payload = b'{"id":"configured-secret","type":"payment.succeeded","data":{"order_id":"secret-order","amount":250}}'
    seed_order("secret-order", total=250)
    sig = signed_webhook(secret_payload, secret=settings.webhook_secret)
    assert client.post(
        "/api/payments/webhook", content=secret_payload,
        headers={**sig, "Content-Type": "application/json"},
    ).status_code == 200


def test_celery_dispatch_tasks_are_registered():
    from app.workers.celery_app import celery_app

    celery_app.loader.import_default_modules()
    assert "dispatch.order_ready" in celery_app.tasks
    assert "dispatch.expire_offer" in celery_app.tasks
    assert "dispatch.publish_pending" in celery_app.tasks
    assert "riders.mark_stale_offline" in celery_app.tasks
    assert celery_app.conf.beat_schedule["mark-stale-riders-offline"]["schedule"] == 5.0
