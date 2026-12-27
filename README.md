# Tomato Live

FastAPI food-dispatch backend with PostgreSQL, Redis GEO, Celery, JWT, SSE tracking, and payment webhooks.

## Start

```bash
Copy-Item .env.example .env
docker compose up --build
```

API: `http://localhost:8000`
Swagger: `http://localhost:8000/docs`

See [ARCHITECTURE.md](./ARCHITECTURE.md) for transaction and concurrency details.

## Deployment status

The supplied Compose file is for local development and isolated testing, not a production deployment.
It publishes the API port on the Docker host, sets the PostgreSQL password in the Compose file,
starts Redis without authentication or TLS, and has no public HTTPS ingress, domain, or deployment
pipeline. The sample JWT/webhook values are not production secrets, and evaluation endpoints must
be disabled outside a dedicated test environment. Do not expose this Compose stack directly to the
public internet; use managed/private data services, production secret management, and an HTTPS
gateway before public deployment.

## Core flow

1. Register a customer with `POST /api/auth/register`, then obtain a JWT from `POST /api/auth/token`.
   Rider and restaurant accounts must be provisioned operationally; evaluation actors are available only
   when `ENABLE_EVAL_ENDPOINTS=true`.
2. Create an order with `Idempotency-Key: <key>`.
3. Send a signed payment webhook.
4. Restaurant accepts the order.
5. Restaurant marks it `READY`; Celery dispatches a rider offer.
6. Rider accepts the offer and updates location every five seconds.
7. The assigned rider updates the order through `PICKED_UP` and `DELIVERED`.
8. Customer follows `GET /api/orders/{id}/track`.

## Rider dispatch and offers

When the restaurant moves a paid order to `READY`, the API records a dispatch outbox row and queues a Celery task. Celery Beat republishes any outbox rows that were not queued successfully. The worker searches Redis GEO within 10 km, nearest first, then confirms each rider is online, has a location newer than 60 seconds, and has capacity.

Capacity includes orders assigned to the rider that are still `READY` or `PICKED_UP`, plus active offers reserved for that rider. Only one active offer is allowed per order. Offers expire after 30 seconds. Dispatch prefers eligible riders who have not yet received that order; after those candidates are exhausted, it can retry a rider whose earlier offer expired or was rejected. Active offers continue to reserve capacity. PostgreSQL row locks serialize assignment and capacity decisions, while the partial unique index is a final guard against duplicate active offers. Rejected candidate row locks are rolled back to a savepoint before dispatch tries another rider, avoiding deadlocks when nearby-rider order differs between simultaneous dispatches.

The rider client should call `POST /api/riders/{rider_id}/location` every five seconds. Each accepted heartbeat updates the database `last_seen`, online flag, Redis GEO position, and a Redis hash containing the timestamp; the hash expires after 60 seconds. Celery Beat runs a stale-rider sweep every five seconds and marks riders offline after 60 seconds without a heartbeat. A valid new heartbeat brings an offline rider online again; capacity and active assignments remain separate dispatch checks. Location freshness is checked from the database, so an old Redis GEO member alone does not make a rider eligible. After location refresh, the rider can retrieve active offers from `GET /api/riders/{rider_id}/offers` and accept one through `POST /api/riders/{rider_id}/offers/{offer_id}/accept`. Offer acceptance assigns the rider while the order remains `READY`; the order status changes to `PICKED_UP` when the assigned rider updates it.

For dispatch troubleshooting, check the order's persisted status and `order_status_history` first. A `READY` transition creates the outbox row; an order still at `ACCEPTED` has not entered dispatch. Then inspect rider `last_seen`, `riders:geo`, the `dispatch_outbox`, and Celery worker/Beat logs. Location stale after 60 seconds is intentionally excluded.

## Real-time tracking and ETA

An authorized customer can track their own order with `GET /api/orders/{order_id}/track`. The order's restaurant and its assigned rider can also track it. Tomato Live has no admin role, so administrator access is not enabled. The endpoint sends `text/event-stream` frames named `tracking`; each JSON snapshot contains `order_id`, `status`, `rider_location`, and `eta_seconds`. It polls PostgreSQL and Redis every two seconds, sends only changed snapshots, and sends SSE comment keepalives every 15 seconds. `DELIVERED` and `CANCELLED` end the stream. A disconnected request stops its stream.

Status comes from PostgreSQL. Coordinates come from the assigned rider's Redis hash, but are included only if the database says that rider is online and the heartbeat is within the configured 60-second freshness window. Missing, stale, malformed, or unavailable location data produces `rider_location: null` and `eta_seconds: null`; no coordinates or ETA are fabricated.

ETA uses straight-line Haversine distance from the latest rider coordinates to the order's delivery coordinates, assumes 28 km/h, and has a 60-second minimum. It is a rough estimate—not road routing or a traffic prediction. A delivered order reports `eta_seconds: 0`.

Browser `EventSource` cannot set the API's Bearer `Authorization` header. Use `fetch` with a stream reader instead:

```javascript
const controller = new AbortController();
const response = await fetch(`/api/orders/${orderId}/track`, {
  headers: {
    Authorization: `Bearer ${token}`,
    Accept: "text/event-stream",
  },
  signal: controller.signal,
});
if (!response.ok || !response.body) throw new Error("Tracking stream failed");

const reader = response.body.getReader();
const decoder = new TextDecoder();
let buffer = "";
while (true) {
  const { value, done } = await reader.read();
  if (done) break;
  buffer += decoder.decode(value, { stream: true });
  let boundary = buffer.indexOf("\n\n");
  while (boundary !== -1) {
    const frame = buffer.slice(0, boundary);
    buffer = buffer.slice(boundary + 2);
    const dataLine = frame.split("\n").find((line) => line.startsWith("data: "));
    if (dataLine) renderTracking(JSON.parse(dataLine.slice(6)));
    boundary = buffer.indexOf("\n\n");
  }
}
// Call controller.abort() when the tracking view is closed.
```

## Customer support

`POST /api/support/ask` accepts an authenticated order ID and question. In Swagger, authorize with a Bearer token and submit:

```json
{
  "order_id": "your-order-id",
  "question": "Has my rider picked up my order?"
}
```

The support route checks that the authenticated customer owns the order before it contacts the local Ollama model or executes any support tool. The owning restaurant and assigned rider retain their existing authorized access. Qwen (`qwen2.5:1.5b`) interprets the question by selecting one of three allowlisted backend tools: current order status/history, fresh rider tracking, or operational delay reason. Tool arguments cannot supply an order ID; each tool is bound to the already-authorized order on the server.

The backend builds the answer and response fields from PostgreSQL and the existing freshness-checked tracking snapshot. It does not use model-generated prose for factual claims, so a model cannot invent an order status, location, or ETA. Delay classifications do not prove an order is late because the database has no delivery deadline. If Ollama is offline, times out, or returns an unsupported tool call, the existing deterministic keyword responder is used instead.

Ollama must already be running on the host and have `qwen2.5:1.5b` available; Tomato Live does not download or install models. Docker Desktop containers use `http://host.docker.internal:11434`, configured for the API service in Compose. Check host Ollama first with `Invoke-WebRequest http://localhost:11434/api/tags`, then check reachability from the API container:

```powershell
docker compose exec api python -c "import urllib.request; print(urllib.request.urlopen('http://host.docker.internal:11434/api/tags', timeout=5).status)"
```

For an API started directly on Windows rather than in Docker, set `$env:OLLAMA_URL = "http://localhost:11434"` before starting Uvicorn. Configure the endpoint, model, and request timeout with `OLLAMA_URL`, `OLLAMA_MODEL`, and `OLLAMA_TIMEOUT_SECONDS`.

It recognizes status, restaurant acceptance, rider pickup, location, ETA, and delay questions. Missing location or ETA is reported as unavailable. Delay reasons are returned as operational categories, not raw internal notes. The project does not store a delivery deadline, so a status-based delay classification cannot prove whether an order is actually late. Invalid input returns 422, a missing order returns 404, unauthenticated requests return 401, and unrelated users receive 403.

Example response:

```json
{
  "order_id": "your-order-id",
  "status": "READY",
  "answer": "Not yet. The current order status is READY.",
  "delay_reason": "Waiting for an available rider",
  "rider_location": null,
  "eta_seconds": null
}
```

## Payment webhook

HMAC format:

```text
X-Signature: t=<unix_seconds>,v1=<hex_hmac>
HMAC-SHA256(WEBHOOK_SECRET, "<t>.<raw_body>")
```

## Tests

Create a local Python environment and run the test suite from the project directory (PowerShell):

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m pytest -q
```

Database schema is applied by the Compose `migrate` service using Alembic. To migrate a local database:

```bash
alembic upgrade head
```

## Load simulator

Run the simulator only against its own local Compose project and database volume. Do not point
`TOMATO_URL` at a deployed host or use the existing `tomato-live` database. The separate Compose
project name below gives the simulator its own network and PostgreSQL volume; `down` stops only
that test stack and intentionally retains its volume.

```powershell
Copy-Item .env.simulator.example .env.simulator
# Edit .env.simulator and replace JWT_SECRET and WEBHOOK_SECRET with different random values.
$SimulatorProject = "tomato-live-sim-$([guid]::NewGuid().ToString('N').Substring(0,8))"
$env:TOMATO_ENV_FILE = ".env.simulator"
$env:API_PORT = "18001"
docker compose -p $SimulatorProject up --build -d
$env:TOMATO_URL = "http://127.0.0.1:18001"
$env:WEBHOOK_SECRET = (Get-Content .env.simulator | Where-Object { $_.StartsWith("WEBHOOK_SECRET=") }).Substring("WEBHOOK_SECRET=".Length)
try {
    python simulator/simulate.py --isolated --riders 100 --orders 300 --concurrency 32 --timeout 120
} finally {
    docker compose -p $SimulatorProject down
    Remove-Item Env:\TOMATO_URL, Env:\TOMATO_ENV_FILE, Env:\API_PORT, Env:\WEBHOOK_SECRET -ErrorAction SilentlyContinue
}
```

The unique Compose project name gives the run its own network and PostgreSQL volume; do not use
`down -v`. The simulator sends recurring location heartbeats while riders move, creates and readies
300 paid orders, polls and accepts offers while dispatch is still running, and moves accepted orders
through `PICKED_UP` and `DELIVERED` so capacity is released using the real API. It does not fake
assignment results. Its report includes acceptance outcomes, dispatch latency, capacity observations,
and read-only verification of assigned orders through the customer API. `--isolated` is mandatory and
the script refuses non-loopback targets. For authoritative totals for offers, expired offers, outbox
failures, duplicates, and rider load, query the isolated PostgreSQL database and worker logs; the API
does not expose terminal Celery task failures. The simulator does not delete test data or volumes.
