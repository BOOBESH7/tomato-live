# Tomato Live architecture notes

## Dispatch and assignment

When a restaurant marks a paid order `READY`, the API commits the order transition and a dispatch-outbox row together. Celery workers consume that work and ask the dispatch service to create an offer. PostgreSQL is the source of truth for order assignment and rider capacity; Redis GEO supplies nearby rider candidates.

An offer reserves capacity until it is accepted, expired, or rejected. Capacity is calculated as the rider's active `READY`/`PICKED_UP` assignments plus active offers. The `uq_one_active_offer_per_order` partial unique index is a database-level guard that allows at most one unaccepted, unexpired offer for an order.

For each order, dispatch prefers eligible riders with no offer history for that order. When those candidates are exhausted, expired or rejected offers do not permanently exclude a rider; the rider can be considered again once the previous offer no longer reserves capacity.

## Transaction and lock behavior

- Dispatch locks the target order first. This serializes workers for the same order and prevents conflicting active offers.
- Each candidate rider is locked while the service checks online/freshness state and capacity. Candidate checks run inside savepoints. When a candidate is missing, offline, stale, or full, rolling back that savepoint releases its row lock before checking the next rider. This preserves Redis's nearest-first choice without retaining locks on skipped riders in a distance-dependent order.
- Offer creation and its capacity reservation commit while the order and selected rider are still locked.
- Offer acceptance locks the order, rider, and offer, then writes `Order.rider_id` and `DispatchOffer.accepted` in the same transaction. A competing request sees the committed assignment or capacity change and gets a conflict instead of assigning again.
- Offer expiration also locks the order before the offer, so expiration and acceptance serialize on the same order.

These are PostgreSQL row-level locks. SQLite ignores `SELECT FOR UPDATE`, so SQLite tests alone do not establish concurrency safety.

## Concurrency verification

`tests/test_postgres_concurrency.py` starts concurrent HTTP requests and dispatch transactions against an explicitly configured PostgreSQL test database. It covers duplicate acceptance, competing orders at capacities one and two, concurrent dispatch, and expiration. The tests require `POSTGRES_TEST_URL` pointing to an isolated database whose name includes `test`; they skip when it is unset.

The PostgreSQL suite includes a synchronized regression case for opposite rider-candidate lock orders. It reproduced a PostgreSQL deadlock before rejected-candidate locks were scoped to savepoints.

## Real-time order tracking

`GET /api/orders/{order_id}/track` authenticates before opening the stream. Existing access is limited to the order's customer, owning restaurant, or assigned rider; Tomato Live has no admin role. The response is one-way SSE with a stable `tracking` event and a small JSON snapshot, not a WebSocket or a second order API.

Each stream polls PostgreSQL for order state and Redis for the rider's latest coordinate hash every two seconds. Redis Pub/Sub is not consumed by the tracking route; order status is still discovered through PostgreSQL polling. The location is published only when the assigned rider is online and its database heartbeat is no older than the configured freshness threshold. Missing or invalid coordinates therefore yield a null location and no ETA.

Unchanged snapshots are suppressed, with a comment keepalive every 15 seconds. The stream checks for an HTTP disconnect between polls and finishes after `DELIVERED` or `CANCELLED`. Every active client has its own polling stream, so database/Redis read load grows with concurrent subscribers.

ETA is a straight-line Haversine distance from the latest fresh rider coordinate to the saved delivery coordinate, divided by the fixed assumed speed of 28 km/h with a 60-second minimum. It is an estimate only; there is no road network, traffic, or map-routing provider. Browser clients using bearer authentication should use `fetch` streaming because native `EventSource` cannot attach a custom Authorization header.

## Customer support

`POST /api/support/ask` uses the locally hosted Ollama model `qwen2.5:1.5b` to select an allowlisted support tool and intent using a constrained JSON response. Docker Compose points the API container to the host Ollama service at `host.docker.internal:11434`; no model is downloaded by the application. Only the user's question and tool choices are sent to Ollama, not order data. Before invoking Ollama or a tool, the route authenticates the caller and checks the caller's association with the requested order.

The backend maps the model's validated tool name and intent to fixed server-side functions bound to the already-authorized order: order status/history, fresh tracking, or operational delay reason. It never accepts a model-supplied order ID, executes model-generated SQL, or uses model prose for factual claims. The response is a small projection grounded in PostgreSQL and the freshness-checked tracking snapshot; raw internal delay notes are not returned. If Ollama is unavailable or its selection is invalid, the existing deterministic responder is used. Missing/stale Redis coordinates or unavailable ETA are reported as unavailable. Delay categories cannot establish lateness because the schema has no delivery deadline. Request validation yields 422, missing orders 404, unauthenticated requests 401, and unauthorized order access 403. Customers are restricted to their own orders; the existing owning-restaurant and assigned-rider access remains supported.
