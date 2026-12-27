import argparse
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from collections import Counter
import hashlib
import hmac
import ipaddress
import json
import math
import os
import threading
import time
import uuid
from statistics import median
from urllib.parse import urlsplit

import httpx


BASE_URL = os.getenv("TOMATO_URL", "http://127.0.0.1:8000").rstrip("/")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "whsec_aiopen_r2_test")
NEAR = {"lat": 13.0827, "lng": 80.2707}


def validate_isolated_target(base_url: str, isolated: bool) -> None:
    if not isolated:
        raise ValueError("Pass --isolated only when the API uses a dedicated test database.")
    parsed = urlsplit(base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("TOMATO_URL must be an HTTP(S) URL on localhost or a loopback IP.")
    host = parsed.hostname.casefold()
    try:
        is_loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        is_loopback = host == "localhost"
    if not is_loopback:
        raise ValueError("Refusing to send simulator data to a non-local API.")


def signed_headers(raw: bytes) -> dict[str, str]:
    timestamp = str(int(time.time()))
    signature = hmac.new(
        WEBHOOK_SECRET.encode(),
        timestamp.encode() + b"." + raw,
        hashlib.sha256,
    ).hexdigest()
    return {"X-Signature": f"t={timestamp},v1={signature}", "Content-Type": "application/json"}


def raise_for_response(response: httpx.Response):
    response.raise_for_status()
    return response.json()


def run_simulation(
    rider_count: int,
    order_count: int,
    concurrency: int,
    timeout: int,
    *,
    isolated: bool = False,
):
    validate_isolated_target(BASE_URL, isolated)
    if rider_count < 1 or order_count < 1 or concurrency < 1 or timeout < 1:
        raise ValueError("Riders, orders, concurrency, and timeout must all be positive.")
    simulation_started_at = time.monotonic()
    run_id = uuid.uuid4().hex
    actors = raise_for_response(httpx.post(
        f"{BASE_URL}/api/eval/actors",
        json={
            "riders": rider_count,
            "restaurants": 10,
            "customers": 50,
            "near": NEAR,
            "rider_capacity": 2,
        },
        timeout=30,
    ))
    customers = actors["customers"]
    restaurants = actors["restaurants"]
    riders = actors["riders"]
    stop_movement = threading.Event()
    operation_failures = []
    heartbeat_counts = {"successful": 0, "failed": 0}
    heartbeat_lock = threading.Lock()
    capacity_lock = threading.Lock()
    active_rider_loads = Counter()
    capacity_violations = 0
    maximum_rider_load = 0
    ready_at = {}
    assignments = []
    assignment_attempts = []
    attempted_offer_ids = set()
    claimed_order_ids = set()
    offer_claim_lock = threading.Lock()
    customer_tokens = {customer["id"]: customer["token"] for customer in customers}

    def send_heartbeats():
        with ThreadPoolExecutor(max_workers=min(32, len(riders))) as heartbeat_pool:
            futures = [
                heartbeat_pool.submit(
                    httpx.post,
                    f"{BASE_URL}/api/riders/{rider['id']}/location",
                    headers={"Authorization": f"Bearer {rider['token']}"},
                    json={"lat": NEAR["lat"], "lng": NEAR["lng"]},
                    timeout=15,
                )
                for rider in riders
            ]
            for future in as_completed(futures):
                try:
                    future.result().raise_for_status()
                    with heartbeat_lock:
                        heartbeat_counts["successful"] += 1
                except Exception:
                    with heartbeat_lock:
                        heartbeat_counts["failed"] += 1
                    raise

    def move_riders():
        cycle = 0
        while not stop_movement.wait(5):
            cycle += 1
            with ThreadPoolExecutor(max_workers=min(32, len(riders))) as movement_pool:
                jobs = [
                    movement_pool.submit(
                        httpx.post,
                        f"{BASE_URL}/api/riders/{rider['id']}/location",
                        headers={"Authorization": f"Bearer {rider['token']}"},
                        json={
                            "lat": NEAR["lat"] + math.sin(cycle / 3 + index) * 0.001,
                            "lng": NEAR["lng"] + math.cos(cycle / 3 + index) * 0.001,
                        },
                        timeout=15,
                    )
                    for index, rider in enumerate(riders)
                ]
                for job in jobs:
                    try:
                        job.result().raise_for_status()
                        with heartbeat_lock:
                            heartbeat_counts["successful"] += 1
                    except Exception as exc:
                        with heartbeat_lock:
                            heartbeat_counts["failed"] += 1
                        operation_failures.append(f"location update: {exc}")

    movement_thread = threading.Thread(target=move_riders, daemon=True)
    movement_thread.start()

    def prepare_order(index: int):
        customer = customers[index % len(customers)]
        restaurant = restaurants[index % len(restaurants)]
        auth = {"Authorization": f"Bearer {customer['token']}"}
        response = httpx.post(
            f"{BASE_URL}/api/orders",
            headers={**auth, "Idempotency-Key": f"sim-{run_id}-{index}"},
            json={
                "restaurant_id": restaurant["id"],
                "delivery_lat": NEAR["lat"] + 0.002,
                "delivery_lng": NEAR["lng"] + 0.002,
                "items": [{"name": "Competition meal", "price": 250, "quantity": 1}],
            },
            timeout=30,
        )
        order = raise_for_response(response)
        raw = json.dumps({
            "id": f"sim-payment-{run_id}-{index}",
            "type": "payment.succeeded",
            "data": {"order_id": order["id"], "amount": 250},
        }, separators=(",", ":")).encode()
        payment = httpx.post(
            f"{BASE_URL}/api/payments/webhook",
            content=raw,
            headers=signed_headers(raw),
            timeout=30,
        )
        raise_for_response(payment)
        restaurant_auth = {"Authorization": f"Bearer {restaurant['token']}"}
        for target in ("ACCEPTED", "READY"):
            status_response = httpx.post(
                f"{BASE_URL}/api/orders/{order['id']}/status",
                headers=restaurant_auth,
                json={"status": target},
                timeout=30,
            )
            raise_for_response(status_response)
        return index, order["id"], customer["id"], time.monotonic()

    def accept_and_complete(rider: dict, offer: dict):
        nonlocal capacity_violations, maximum_rider_load
        headers = {"Authorization": f"Bearer {rider['token']}"}
        response = httpx.post(
            f"{BASE_URL}/api/riders/{rider['id']}/offers/{offer['offer_id']}/accept",
            headers=headers,
            timeout=15,
        )
        accepted_at = time.monotonic() if response.status_code == 200 else None
        lifecycle_failures = []
        if accepted_at is not None:
            with capacity_lock:
                active_rider_loads[rider["id"]] += 1
                maximum_rider_load = max(
                    maximum_rider_load,
                    active_rider_loads[rider["id"]],
                )
                if active_rider_loads[rider["id"]] > rider["capacity"]:
                    capacity_violations += 1
            for status in ("PICKED_UP", "DELIVERED"):
                try:
                    status_response = httpx.post(
                        f"{BASE_URL}/api/orders/{offer['order_id']}/status",
                        headers=headers,
                        json={"status": status},
                        timeout=15,
                    )
                    status_response.raise_for_status()
                    if status == "DELIVERED":
                        with capacity_lock:
                            active_rider_loads[rider["id"]] -= 1
                except Exception as exc:
                    lifecycle_failures.append(f"{status}: {exc}")
        return response, accepted_at, lifecycle_failures

    def poll_and_accept(rider: dict):
        headers = {"Authorization": f"Bearer {rider['token']}"}
        try:
            response = httpx.get(
                f"{BASE_URL}/api/riders/{rider['id']}/offers",
                headers=headers,
                timeout=15,
            )
            offers = raise_for_response(response)["offers"]
        except Exception as exc:
            return {
                "poll_error": str(exc),
                "assignments": [],
                "attempts": [],
                "lifecycle_failures": [],
            }

        accepted_assignments = []
        attempts = []
        lifecycle_failures = []
        for offer in offers:
            with offer_claim_lock:
                if (
                    offer["order_id"] not in ready_at
                    or offer["order_id"] in claimed_order_ids
                    or offer["offer_id"] in attempted_offer_ids
                ):
                    continue
                claimed_order_ids.add(offer["order_id"])
                attempted_offer_ids.add(offer["offer_id"])
            try:
                accept_response, accepted_at, lifecycle_errors = accept_and_complete(
                    rider,
                    offer,
                )
            except Exception as exc:
                with offer_claim_lock:
                    claimed_order_ids.discard(offer["order_id"])
                attempts.append({
                    "order_id": offer["order_id"],
                    "rider_id": rider["id"],
                    "offer_id": offer["offer_id"],
                    "result": "error",
                    "error": str(exc),
                })
                continue

            lifecycle_failures.extend(
                f"order {offer['order_id']} lifecycle {failure}"
                for failure in lifecycle_errors
            )
            if accept_response.status_code == 200:
                accepted = accept_response.json()
                accepted_assignments.append({
                    "order_id": accepted["id"],
                    "rider_id": accepted["rider_id"],
                    "latency_seconds": (
                        accepted_at - ready_at[accepted["id"]]["time"]
                    ),
                    "accepted_at_seconds": accepted_at,
                })
                attempts.append({
                    "order_id": offer["order_id"],
                    "rider_id": rider["id"],
                    "offer_id": offer["offer_id"],
                    "result": "success",
                    "status_code": accept_response.status_code,
                })
                continue

            with offer_claim_lock:
                claimed_order_ids.discard(offer["order_id"])
            try:
                detail = accept_response.json().get("detail")
            except ValueError:
                detail = accept_response.text[:300]
            attempts.append({
                "order_id": offer["order_id"],
                "rider_id": rider["id"],
                "offer_id": offer["offer_id"],
                "result": "failed",
                "status_code": accept_response.status_code,
                "detail": detail,
            })
        return {
            "poll_error": None,
            "assignments": accepted_assignments,
            "attempts": attempts,
            "lifecycle_failures": lifecycle_failures,
        }

    def record_prepared_order(future):
        try:
            _, order_id, customer_id, ready_time = future.result()
            ready_at[order_id] = {
                "time": ready_time,
                "customer_token": customer_tokens[customer_id],
            }
        except Exception as exc:
            operation_failures.append(f"order preparation: {exc}")

    try:
        send_heartbeats()
        deadline = time.monotonic() + timeout
        with ThreadPoolExecutor(max_workers=concurrency) as prepare_pool:
            preparing = {
                prepare_pool.submit(prepare_order, index): index
                for index in range(order_count)
            }
            while time.monotonic() < deadline and (
                preparing or len(assignments) < len(ready_at)
            ):
                if preparing:
                    completed, _ = wait(
                        preparing,
                        timeout=0,
                        return_when=FIRST_COMPLETED,
                    )
                    for future in completed:
                        preparing.pop(future)
                        record_prepared_order(future)

                if not ready_at:
                    time.sleep(0.1)
                    continue

                with ThreadPoolExecutor(max_workers=min(32, len(riders))) as pool:
                    poll_futures = [
                        pool.submit(poll_and_accept, rider)
                        for rider in riders
                    ]
                    for future in as_completed(poll_futures):
                        try:
                            result = future.result()
                        except Exception as exc:
                            operation_failures.append(f"offer poll/accept: {exc}")
                            continue
                        if result["poll_error"]:
                            operation_failures.append(
                                f"offer poll: {result['poll_error']}"
                            )
                        assignments.extend(result["assignments"])
                        assignment_attempts.extend(result["attempts"])
                        operation_failures.extend(result["lifecycle_failures"])
                        for attempt in result["attempts"]:
                            if (
                                attempt["result"] == "error"
                                or (
                                    attempt["result"] == "failed"
                                    and attempt["status_code"] not in {403, 409, 410}
                                )
                            ):
                                operation_failures.append(
                                    f"offer accept: {attempt.get('error') or attempt.get('detail')}"
                                )
                if len(assignments) < len(ready_at) or preparing:
                    time.sleep(0.5)
        for future in as_completed(preparing):
            record_prepared_order(future)
    finally:
        stop_movement.set()
        movement_thread.join(timeout=10)

    state_verification = []
    verification_failures = []
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        state_futures = {
            pool.submit(
                httpx.get,
                f"{BASE_URL}/api/orders/{order_id}",
                headers={"Authorization": f"Bearer {entry['customer_token']}"},
                timeout=15,
            ): order_id
            for order_id, entry in ready_at.items()
        }
        for future in as_completed(state_futures):
            order_id = state_futures[future]
            try:
                state = raise_for_response(future.result())
                state_verification.append({
                    "order_id": order_id,
                    "rider_id": state["rider_id"],
                })
            except Exception as exc:
                verification_failures.append(f"{order_id}: {exc}")

    assignment_counts = Counter(item["order_id"] for item in assignments)
    latencies = [item["latency_seconds"] for item in assignments]
    sorted_latencies = sorted(latencies)
    verified_assignments = [entry for entry in state_verification if entry["rider_id"]]
    database_assigned_orders = {
        entry["order_id"] for entry in verified_assignments
    }
    unassigned_orders = [
        {
            "order_id": order_id,
            "reason": next(
                (
                    f"Offer acceptance failed: {attempt['detail']}"
                    for attempt in reversed(assignment_attempts)
                    if attempt["order_id"] == order_id and attempt.get("detail")
                ),
                "No accepted assignment before the simulator timeout",
            ),
        }
        for order_id in ready_at
        if order_id not in database_assigned_orders
    ]
    first_ready_at = min(
        (entry["time"] for entry in ready_at.values()),
        default=None,
    )
    final_assignment_at = max(
        (item["accepted_at_seconds"] for item in assignments),
        default=None,
    )
    return {
        "actors": {
            "riders": len(riders),
            "orders_requested": order_count,
            "rider_capacity": 2,
        },
        "orders_ready": len(ready_at),
        "orders_not_ready": max(0, order_count - len(ready_at)),
        "location_heartbeats": heartbeat_counts,
        "assigned": len(database_assigned_orders),
        "unassigned": len(ready_at) - len(database_assigned_orders),
        "successful_acceptances": len(assignments),
        "successful_assignments": [
            {
                key: value
                for key, value in assignment.items()
                if key != "accepted_at_seconds"
            }
            for assignment in assignments
        ],
        "failed_assignments": unassigned_orders,
        "assignment_attempts": {
            "successful": sum(item["result"] == "success" for item in assignment_attempts),
            "failed": sum(item["result"] == "failed" for item in assignment_attempts),
            "errors": sum(item["result"] == "error" for item in assignment_attempts),
            "details": assignment_attempts,
        },
        "overall_success_rate_percent": round(
            len(database_assigned_orders) / order_count * 100, 2
        ) if order_count else 0,
        "ready_order_success_rate_percent": round(
            len(database_assigned_orders) / len(ready_at) * 100, 2
        ) if ready_at else 0,
        "assignment_latency_seconds": {
            "mean": round(sum(latencies) / len(latencies), 3) if latencies else None,
            "median": round(median(latencies), 3) if latencies else None,
            "p95": (
                round(sorted_latencies[math.ceil(0.95 * len(sorted_latencies)) - 1], 3)
                if sorted_latencies else None
            ),
            "max": round(max(latencies), 3) if latencies else None,
        },
        "dispatch_completion_seconds": (
            round(final_assignment_at - first_ready_at, 3)
            if first_ready_at is not None and final_assignment_at is not None
            and len(database_assigned_orders) == len(ready_at)
            else None
        ),
        "elapsed_seconds": round(time.monotonic() - simulation_started_at, 3),
        "duplicate_assignments": sum(count > 1 for count in assignment_counts.values()),
        "active_assignment_verification": {
            "orders_checked": len(state_verification),
            "assigned_in_database": len(verified_assignments),
            "verification_failures": verification_failures,
        },
        "capacity_violations": capacity_violations,
        "maximum_rider_load_observed": maximum_rider_load,
        "http_or_location_failures": len(operation_failures),
        "operation_failure_details": operation_failures,
        "celery_failed_jobs": "not observable through the current API",
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--riders", type=int, default=100)
    parser.add_argument("--orders", type=int, default=300)
    parser.add_argument("--concurrency", type=int, default=32)
    parser.add_argument("--timeout", type=int, default=120)
    parser.add_argument(
        "--isolated",
        action="store_true",
        help="Confirm TOMATO_URL targets an isolated test API on localhost.",
    )
    args = parser.parse_args()
    try:
        report = run_simulation(
            args.riders,
            args.orders,
            args.concurrency,
            args.timeout,
            isolated=args.isolated,
        )
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(report, indent=2))
