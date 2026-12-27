import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from app.database import Base, get_db
from app.main import app
from app.models.entities import (
    DispatchOffer,
    DispatchOutbox,
    Order,
    OrderStatus,
    Restaurant,
    Rider,
    User,
    UserRole,
)
from app.utils.security import create_token

POSTGRES_TEST_URL = os.getenv("POSTGRES_TEST_URL")


@pytest.fixture(scope="module")
def pg_session_factory():
    if not POSTGRES_TEST_URL:
        pytest.skip("Set POSTGRES_TEST_URL to run PostgreSQL concurrency tests")
    url = make_url(POSTGRES_TEST_URL)
    if url.get_backend_name() != "postgresql" or "test" not in (url.database or "").lower():
        pytest.fail("POSTGRES_TEST_URL must target an isolated PostgreSQL database with 'test' in its name")

    from sqlalchemy import create_engine

    engine = create_engine(
        POSTGRES_TEST_URL,
        pool_pre_ping=True,
        pool_size=8,
        max_overflow=8,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    yield factory
    engine.dispose()


@pytest.fixture
def postgres_app(pg_session_factory, monkeypatch):
    def override_db():
        with pg_session_factory() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, override_db)


def _scenario(pg_session_factory, capacities: list[int], order_count: int):
    prefix = f"pg-{uuid.uuid4().hex}"
    customer_id = f"{prefix}-customer"
    restaurant_ids = [
        f"{prefix}-restaurant-{index}" for index in range(order_count)
    ]
    rider_ids = [f"{prefix}-rider-{index}" for index in range(len(capacities))]
    order_ids = [f"{prefix}-order-{index}" for index in range(order_count)]

    with pg_session_factory() as db:
        db.add_all([
            User(id=customer_id, role=UserRole.CUSTOMER),
            *(User(id=restaurant_id, role=UserRole.RESTAURANT) for restaurant_id in restaurant_ids),
            *(User(id=rider_id, role=UserRole.RIDER) for rider_id in rider_ids),
        ])
        db.flush()
        db.add_all([
            Restaurant(id=restaurant_id, lat=13.0827, lng=80.2707 + index * 0.001)
            for index, restaurant_id in enumerate(restaurant_ids)
        ])
        now = datetime.now(timezone.utc)
        db.add_all([
            Rider(
                id=rider_id,
                capacity=capacity,
                online=True,
                lat=13.0827,
                lng=80.2707,
                last_seen=now,
            )
            for rider_id, capacity in zip(rider_ids, capacities)
        ])
        db.flush()
        db.add_all([
            Order(
                id=order_id,
                customer_id=customer_id,
                restaurant_id=restaurant_ids[index],
                status=OrderStatus.READY,
                total=100,
                paid=True,
                delivery_lat=13.1,
                delivery_lng=80.3,
                items={},
            )
            for index, order_id in enumerate(order_ids)
        ])
        db.commit()

    return {
        "prefix": prefix,
        "restaurant_ids": restaurant_ids,
        "rider_ids": rider_ids,
        "order_ids": order_ids,
    }


def _seed_offers(pg_session_factory, scenario, assignments: list[tuple[int, int]]):
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=60)
    offers = [
        DispatchOffer(
            id=f"{scenario['prefix']}-offer-{index}",
            order_id=scenario["order_ids"][order_index],
            rider_id=scenario["rider_ids"][rider_index],
            expires_at=expires_at,
        )
        for index, (order_index, rider_index) in enumerate(assignments)
    ]
    with pg_session_factory() as db:
        db.add_all(offers)
        db.commit()
    return [offer.id for offer in offers]


def _accept_action(path_rider_id: str, offer_id: str, token_user_id: str):
    def action():
        with TestClient(app) as client:
            return client.post(
                f"/api/riders/{path_rider_id}/offers/{offer_id}/accept",
                headers={
                    "Authorization": (
                        f"Bearer {create_token(token_user_id, UserRole.RIDER.value)}"
                    )
                },
            )

    return action


def _run_concurrently(actions):
    start = threading.Barrier(len(actions))

    def run(action):
        start.wait(timeout=15)
        return action()

    with ThreadPoolExecutor(max_workers=len(actions)) as executor:
        futures = [executor.submit(run, action) for action in actions]
        return [future.result(timeout=30) for future in futures]


class _GeoRedis:
    def __init__(self, rider_ids: list[str]):
        self.rider_ids = rider_ids

    def geosearch(self, *_args, **_kwargs):
        return self.rider_ids

    def publish(self, *_args, **_kwargs):
        return 1


def test_two_riders_racing_for_one_offer_only_owner_can_accept(postgres_app, pg_session_factory):
    scenario = _scenario(pg_session_factory, [1, 1], 1)
    offer_id = _seed_offers(pg_session_factory, scenario, [(0, 0)])[0]
    owner_id, other_id = scenario["rider_ids"]

    responses = _run_concurrently([
        _accept_action(owner_id, offer_id, owner_id),
        _accept_action(other_id, offer_id, other_id),
    ])

    assert sorted(response.status_code for response in responses) == [200, 403]
    with pg_session_factory() as db:
        order = db.get(Order, scenario["order_ids"][0])
        offer = db.get(DispatchOffer, offer_id)
        assert order.rider_id == owner_id
        assert offer.accepted is True


def test_duplicate_accept_requests_serialize_on_order(postgres_app, pg_session_factory):
    scenario = _scenario(pg_session_factory, [1], 1)
    rider_id = scenario["rider_ids"][0]
    offer_id = _seed_offers(pg_session_factory, scenario, [(0, 0)])[0]

    responses = _run_concurrently([
        _accept_action(rider_id, offer_id, rider_id),
        _accept_action(rider_id, offer_id, rider_id),
    ])

    assert sorted(response.status_code for response in responses) == [200, 409]
    with pg_session_factory() as db:
        order = db.get(Order, scenario["order_ids"][0])
        accepted_count = db.scalar(
            select(func.count(DispatchOffer.id)).where(
                DispatchOffer.order_id == order.id,
                DispatchOffer.accepted.is_(True),
            )
        )
        assert order.rider_id == rider_id
        assert accepted_count == 1


def test_two_orders_competing_for_capacity_one_only_one_accepts(postgres_app, pg_session_factory):
    scenario = _scenario(pg_session_factory, [1], 2)
    rider_id = scenario["rider_ids"][0]
    offer_ids = _seed_offers(pg_session_factory, scenario, [(0, 0), (1, 0)])

    responses = _run_concurrently([
        _accept_action(rider_id, offer_id, rider_id) for offer_id in offer_ids
    ])

    assert sorted(response.status_code for response in responses) == [200, 409]
    with pg_session_factory() as db:
        assigned_count = db.scalar(
            select(func.count(Order.id)).where(
                Order.rider_id == rider_id,
                Order.status.in_([OrderStatus.READY, OrderStatus.PICKED_UP]),
            )
        )
        accepted_count = db.scalar(
            select(func.count(DispatchOffer.id)).where(
                DispatchOffer.rider_id == rider_id,
                DispatchOffer.accepted.is_(True),
            )
        )
        assert assigned_count == accepted_count == 1


def test_capacity_two_accepts_two_simultaneous_assignments(postgres_app, pg_session_factory):
    scenario = _scenario(pg_session_factory, [2], 2)
    rider_id = scenario["rider_ids"][0]
    offer_ids = _seed_offers(pg_session_factory, scenario, [(0, 0), (1, 0)])

    responses = _run_concurrently([
        _accept_action(rider_id, offer_id, rider_id) for offer_id in offer_ids
    ])

    assert [response.status_code for response in responses] == [200, 200]
    with pg_session_factory() as db:
        assigned_count = db.scalar(
            select(func.count(Order.id)).where(
                Order.rider_id == rider_id,
                Order.status.in_([OrderStatus.READY, OrderStatus.PICKED_UP]),
            )
        )
        assert assigned_count == 2


def test_simultaneous_dispatch_tasks_create_one_offer_for_same_order(
    postgres_app, pg_session_factory, monkeypatch
):
    from app.services import dispatch as dispatch_service
    from app.workers import dispatch_worker

    scenario = _scenario(pg_session_factory, [1], 1)
    rider_id = scenario["rider_ids"][0]
    with pg_session_factory() as db:
        db.add(DispatchOutbox(order_id=scenario["order_ids"][0]))
        db.commit()

    monkeypatch.setattr(
        dispatch_service,
        "redis_client",
        lambda: _GeoRedis([rider_id]),
    )
    monkeypatch.setattr(dispatch_worker, "SessionLocal", pg_session_factory)
    monkeypatch.setattr(
        dispatch_worker.expire_offer,
        "apply_async",
        lambda *_args, **_kwargs: SimpleNamespace(id="test-expiry-task"),
    )

    results = _run_concurrently([
        lambda: dispatch_worker.dispatch_order_ready.run(scenario["order_ids"][0]),
        lambda: dispatch_worker.dispatch_order_ready.run(scenario["order_ids"][0]),
    ])

    assert results[0] == results[1]
    with pg_session_factory() as db:
        active_count = db.scalar(
            select(func.count(DispatchOffer.id)).where(
                DispatchOffer.order_id == scenario["order_ids"][0],
                DispatchOffer.accepted.is_(False),
                DispatchOffer.expired.is_(False),
            )
        )
        assert active_count == 1


def test_two_dispatch_tasks_reserve_capacity_one_atomically(
    postgres_app, pg_session_factory, monkeypatch
):
    from app.services import dispatch as dispatch_service

    scenario = _scenario(pg_session_factory, [1], 2)
    rider_id = scenario["rider_ids"][0]
    monkeypatch.setattr(
        dispatch_service,
        "redis_client",
        lambda: _GeoRedis([rider_id]),
    )

    def dispatch(order_id):
        with pg_session_factory() as db:
            return dispatch_service.create_next_offer(db, order_id)

    results = _run_concurrently([
        lambda: dispatch(scenario["order_ids"][0]),
        lambda: dispatch(scenario["order_ids"][1]),
    ])

    assert sum(result is not None for result in results) == 1
    with pg_session_factory() as db:
        active_count = db.scalar(
            select(func.count(DispatchOffer.id)).where(
                DispatchOffer.rider_id == rider_id,
                DispatchOffer.accepted.is_(False),
                DispatchOffer.expired.is_(False),
            )
        )
        assert active_count == 1


def test_dispatch_does_not_deadlock_when_full_rider_distance_order_differs(
    postgres_app, pg_session_factory, monkeypatch
):
    from app.services import dispatch as dispatch_service

    scenario = _scenario(pg_session_factory, [1, 1], 4)
    rider_a, rider_b = scenario["rider_ids"]
    _seed_offers(pg_session_factory, scenario, [(0, 0), (1, 1)])

    class OppositeGeoOrders:
        def geosearch(self, _key, *, longitude, **_kwargs):
            return [rider_a, rider_b] if longitude < 80.2732 else [rider_b, rider_a]

    monkeypatch.setattr(dispatch_service, "redis_client", OppositeGeoOrders)
    lock_barrier = threading.Barrier(2)
    thread_state = threading.local()

    def synchronize_first_rider_lock(
        _connection, _cursor, statement, _parameters, _context, _executemany
    ):
        sql = statement.upper()
        if "FROM RIDERS" not in sql or "FOR UPDATE" not in sql:
            return
        lock_count = getattr(thread_state, "rider_lock_count", 0) + 1
        thread_state.rider_lock_count = lock_count
        if lock_count == 1:
            lock_barrier.wait(timeout=10)

    engine = pg_session_factory.kw["bind"]
    event.listen(engine, "after_cursor_execute", synchronize_first_rider_lock)
    try:
        def dispatch(order_id):
            with pg_session_factory() as db:
                return dispatch_service.create_next_offer(db, order_id)

        results = _run_concurrently([
            lambda: dispatch(scenario["order_ids"][2]),
            lambda: dispatch(scenario["order_ids"][3]),
        ])
    finally:
        event.remove(engine, "after_cursor_execute", synchronize_first_rider_lock)

    assert results == [None, None]


def test_expired_offer_is_reassigned_to_another_eligible_rider(
    postgres_app, pg_session_factory, monkeypatch
):
    from app.services import dispatch as dispatch_service
    from app.workers import dispatch_worker

    scenario = _scenario(pg_session_factory, [1, 1], 1)
    first_rider, next_rider = scenario["rider_ids"]
    monkeypatch.setattr(
        dispatch_service,
        "redis_client",
        lambda: _GeoRedis([first_rider, next_rider]),
    )
    monkeypatch.setattr(dispatch_worker, "SessionLocal", pg_session_factory)
    monkeypatch.setattr(
        dispatch_worker.expire_offer,
        "apply_async",
        lambda *_args, **_kwargs: SimpleNamespace(id="test-expiry-task"),
    )
    monkeypatch.setattr(
        dispatch_worker.dispatch_order_ready,
        "delay",
        lambda order_id: dispatch_worker.dispatch_order_ready.run(order_id),
    )

    with pg_session_factory() as db:
        first_offer = dispatch_service.create_next_offer(db, scenario["order_ids"][0])
        first_offer.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.commit()
        first_offer_id = first_offer.id

    assert dispatch_worker.expire_offer.run(first_offer_id) == "expired"
    with pg_session_factory() as db:
        first_offer = db.get(DispatchOffer, first_offer_id)
        order = db.get(Order, scenario["order_ids"][0])
        active_offer = db.scalar(
            select(DispatchOffer).where(
                DispatchOffer.order_id == order.id,
                DispatchOffer.accepted.is_(False),
                DispatchOffer.expired.is_(False),
            )
        )
        assert first_offer.expired is True
        assert active_offer is not None
        assert active_offer.rider_id == next_rider
        assert order.rider_id is None


def test_repeated_dispatch_retries_reuse_one_active_offer(
    postgres_app, pg_session_factory, monkeypatch
):
    from app.services import dispatch as dispatch_service
    from app.workers import dispatch_worker

    scenario = _scenario(pg_session_factory, [2], 1)
    rider_id = scenario["rider_ids"][0]
    monkeypatch.setattr(
        dispatch_service,
        "redis_client",
        lambda: _GeoRedis([rider_id]),
    )
    monkeypatch.setattr(dispatch_worker, "SessionLocal", pg_session_factory)
    monkeypatch.setattr(
        dispatch_worker.expire_offer,
        "apply_async",
        lambda *_args, **_kwargs: SimpleNamespace(id="test-expiry-task"),
    )

    results = [
        dispatch_worker.dispatch_order_ready.run(scenario["order_ids"][0])
        for _ in range(5)
    ]

    assert len(set(results)) == 1
    with pg_session_factory() as db:
        active_count = db.scalar(
            select(func.count(DispatchOffer.id)).where(
                DispatchOffer.order_id == scenario["order_ids"][0],
                DispatchOffer.accepted.is_(False),
                DispatchOffer.expired.is_(False),
            )
        )
        assert active_count == 1


def test_order_stays_pending_without_eligible_rider_and_dispatches_after_recovery(
    postgres_app, pg_session_factory, monkeypatch
):
    from app.services import dispatch as dispatch_service

    scenario = _scenario(pg_session_factory, [1], 1)
    rider_id = scenario["rider_ids"][0]
    monkeypatch.setattr(
        dispatch_service,
        "redis_client",
        lambda: _GeoRedis([rider_id]),
    )
    with pg_session_factory() as db:
        rider = db.get(Rider, rider_id)
        rider.online = False
        db.commit()
        assert dispatch_service.create_next_offer(db, scenario["order_ids"][0]) is None
        order = db.get(Order, scenario["order_ids"][0])
        assert order.status == OrderStatus.READY
        assert order.rider_id is None

        rider = db.get(Rider, rider_id)
        rider.online = True
        rider.last_seen = datetime.now(timezone.utc)
        db.commit()
        offer = dispatch_service.create_next_offer(db, scenario["order_ids"][0])
        assert offer is not None
        assert offer.rider_id == rider_id


def test_expired_offer_cannot_be_accepted_and_state_stays_unassigned(
    postgres_app, pg_session_factory
):
    scenario = _scenario(pg_session_factory, [1], 1)
    rider_id = scenario["rider_ids"][0]
    offer_id = f"{scenario['prefix']}-expired-offer"
    with pg_session_factory() as db:
        db.add(DispatchOffer(
            id=offer_id,
            order_id=scenario["order_ids"][0],
            rider_id=rider_id,
            expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
        ))
        db.commit()

    response = _run_concurrently([
        _accept_action(rider_id, offer_id, rider_id),
    ])[0]

    assert response.status_code == 410
    with pg_session_factory() as db:
        order = db.get(Order, scenario["order_ids"][0])
        offer = db.get(DispatchOffer, offer_id)
        assert order.rider_id is None
        assert offer.expired is True
        assert offer.accepted is False
