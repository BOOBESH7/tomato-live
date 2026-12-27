# Tomato Live competition-readiness QA

**Audit date:** 2026-12-26  
**Scope:** Existing codebase review, deterministic API/service tests, SQLite migration smoke check, and local FastAPI smoke test.

## Summary

**Result: partially validated; not yet verified competition-ready under the required distributed runtime.** The deterministic suite and local API smoke checks pass. PostgreSQL, Redis, Docker Compose, Celery worker/beat, and the 100-rider/200-order stress scenario could not be run because Docker is unavailable and no PostgreSQL or Redis service is listening locally.

## Priority 3 concurrency follow-up — 2026-12-26

The original audit above recorded the environment available at that time. A later targeted run used an isolated PostgreSQL 16 container backed by temporary `tmpfs` storage; it did not connect to or alter the existing Tomato database or its Docker volume.

- PostgreSQL integration tests: **8 passed**. The tests use barrier-started concurrent HTTP requests or database transactions for acceptance, capacity, dispatch, and expiration.
- A synchronized test forced two dispatch transactions to lock full riders in opposite Redis-distance order. Before the fix PostgreSQL raised `DeadlockDetected`. After scoping each candidate rider lock to a savepoint, the same regression test passed without a deadlock.
- Capacity-one concurrent acceptance and dispatch each allowed only one reservation/assignment. Capacity two allowed two simultaneous acceptances. Duplicate acceptance returned one success and one conflict; the other rider attempting an offer returned 403. Expired acceptance returned 410 and left the order unassigned.
- Existing affected SQLite dispatch/acceptance tests: **5 passed**. These remain useful for ordinary behavior but do not prove row-lock semantics.
- No schema or migration change was needed. Production changes were limited to `app/services/dispatch.py`; the PostgreSQL tests are in `tests/test_postgres_concurrency.py`.
- The isolated PostgreSQL test database was not a Docker volume. No existing actors were recreated and no production database rows were changed.

## Priority 4 tracking follow-up — 2026-12-27

- Focused SSE/tracking suite: **5 passed**. It exercised the authenticated `StreamingResponse`, event framing, status changes, disconnection, independent tracking streams, role access, and ETA/location availability.
- Tracking status is read from PostgreSQL; rider coordinates are read from Redis only when the assigned rider is online and its database heartbeat is fresh. Missing/stale/invalid location data produces null location and ETA.
- ETA is based on straight-line Haversine distance using a fixed 28 km/h assumption and 60-second minimum. It is not a road-route or live-traffic prediction.
- This verification used FastAPI `TestClient` plus direct stream-iterator checks; no browser frontend or external network/SSE proxy was tested. Redis Pub/Sub has a location publisher but no SSE subscriber; the endpoint uses two-second polling.
- Access remains customer-own-order, owning restaurant, or assigned rider. Per the requested scope, no admin role was added.

## Priority 5 customer support follow-up — 2026-12-27

- Implemented deterministic question handling for order status, restaurant acceptance, rider pickup, location, ETA, and delay questions. No LLM or paid external AI API is used.
- PostgreSQL supplies the current order and status history. Existing tracking logic supplies only fresh Redis rider coordinates and an ETA when available.
- Added request validation and tests for status/pickup answers, location availability, authorization, missing/invalid order IDs, delay classification, cancelled/delivered orders, and filtering raw internal delay notes.
- Focused support endpoint tests plus the affected existing support/tracking regression: **4 passed, 0 failed** (three new support tests and one existing combined test). The run emitted 23 existing Starlette/python-jose deprecation warnings.
- Tests used FastAPI `TestClient`, in-memory SQLite, and a Redis test double; no live database records or Docker volumes were changed.
- Delay classifications describe the current operational stage. Because no delivery deadline/SLA is stored, the endpoint does not claim to prove that an order is late.

## 1. Passed checks

- `pytest -q`: **16 passed**.
- `compileall` for `app`, `migrations`, `tests`, and `simulator`: passed.
- Alembic initial upgrade, `alembic check`, downgrade, and re-upgrade: passed on a temporary SQLite database; no schema drift detected.
- Docker Compose YAML parsed; six services are defined: API, migration, PostgreSQL, Redis, Celery worker, and Celery beat.
- FastAPI started against the migrated SQLite database:
  - `/health`: 200
  - `/docs`: 200
  - `/openapi.json`: 13 registered paths
- Deterministic tests cover:
  - Missing/reused idempotency keys, per-customer scoping, payload mismatch, and invalid order values.
  - HMAC success, forged and stale signatures, event replay, missing order, and amount mismatch.
  - Payment-gated acceptance, role/state transitions, cancellation rules, and status history.
  - Nearest eligible dispatch selection, offline/stale rider exclusion, capacity reservations, expiry, and rejection of a second sequential accept.
  - GPS coordinate validation and Redis GEO/hash update behavior via a test double.
  - SSE status/location/ETA shape, support answers from persisted data, missing GPS, and access control.
  - Exact evaluation actor response shape and usable returned rider token.
  - Dispatch outbox recovery after a simulated broker outage.
  - Celery task registration.

The webhook test uses the configured competition test secret and verifies a signed event; the secret is not reproduced here.

## 2. Failed or blocked checks

- Docker startup was **blocked**: `docker` is not installed or available on `PATH`.
- Local service probes found no listener on PostgreSQL `5432` or Redis `6379`; no local `psql`, `pg_ctl`, or Redis executable was available.
- The simulator was attempted with `--riders 100 --orders 200 --concurrency 32`.
  - With evaluation disabled, actor creation correctly returned 404.
  - With evaluation enabled, actor creation returned 500 because Redis refused the connection.
  - The run stopped before creating orders; **no stress metrics were produced**.
- PostgreSQL migrations, Redis GEO behavior, live Celery worker/beat execution, and PostgreSQL row-lock behavior were not run.
- No real parallel-worker or simultaneous-rider-acceptance measurement was possible. SQLite tests do not prove PostgreSQL locking behavior.

## 3. Bugs fixed during audit

- Replaced unauthenticated role-selecting token issuance with password-backed customer registration/login; roles now come from persisted user records.
- Made order creation and its idempotency record one transaction; scoped keys per customer and reject reuse with a different request payload.
- Validated order line items, computed totals, and rejected mismatched totals and non-finite/out-of-range coordinates.
- Added row locks for order state changes, dispatch selection, rider capacity checks, and offer acceptance.
- Added a database uniqueness constraint for one active offer per order and rider-capacity reservations for outstanding offers.
- Corrected nearest-rider search radius to 10 km; ignore offline and over-60-second-stale riders.
- Fixed rider-online assignment and Redis location expiry; location state now shares the configured staleness threshold.
- Enforced restaurant/rider/customer ownership for transitions, tracking, and support; restricted cancellation after pickup.
- Hardened webhook parsing/signature checks and replay handling; payment mismatch does not mark an order paid.
- Replaced non-atomic dispatch enqueue with a transactional dispatch outbox and periodic Celery beat publisher.
- Corrected worker task imports/retries, 30-second offer expiry handling, and non-dispatchable-order handling.
- Moved SSE polling to short-lived database sessions and removed fabricated ETA values when location is unavailable.
- Added a static initial Alembic migration, migration startup service, Celery beat service, and `.dockerignore`.
- Sanitized validation error responses so NaN inputs return 422 instead of causing a response-serialization 500.

## 4. API coverage

All required paths are registered and exercised in deterministic tests:

| Endpoint | Deterministic coverage |
|---|---|
| `POST /api/orders` | Idempotency, cross-customer scope, invalid input |
| `POST /api/orders/{id}/status` | Payment gate, role/state transitions, cancellation, history, enqueue recovery |
| `GET /api/orders/{id}` | Authorized details and cross-customer denial |
| `POST /api/riders/{id}/location` | Coordinates, Redis GEO/hash updates |
| `GET /api/riders/{id}/offers` | Exact response shape |
| `POST /api/riders/{id}/offers/{offerId}/accept` | Assignment, capacity, duplicate/expired offer rejection |
| `GET /api/orders/{id}/track` | SSE status, fresh rider location/ETA, ownership, stream termination |
| `POST /api/payments/webhook` | Signature, staleness, replay, amount validation |
| `POST /api/support/ask` | Real order status, unavailable GPS, invalid ID, authorization |
| `POST /api/eval/actors` | Exact response fields and token usability |

Authentication endpoints and health/docs were also smoke-tested.

## 5. Concurrency and stress results

| Metric/check | Result |
|---|---|
| Assignment latency | Not measured; stress setup blocked at Redis |
| Duplicate assignments under concurrent dispatch workers | Verified on isolated PostgreSQL: same-order dispatch produced one active offer |
| Capacity violations under concurrency | Verified on isolated PostgreSQL: capacity one admitted one assignment; capacity two admitted two |
| Celery failed jobs | Not measured with a live broker/worker |
| Unassigned orders under load | Not measured |
| Deterministic selection/capacity checks | Passed using SQLite and a Redis test double |
| Concurrent accepts | Verified on isolated PostgreSQL: duplicate acceptance returned one success/one 409; capacity-one competition returned one success/one 409 |
| Opposite-order rider locks | Deadlock reproduced before fix and regression test passed after savepoint lock release |

The targeted PostgreSQL tests verify the listed lock and capacity cases. They do not replace a production-scale load test or prove every possible workload race-free.

## 6. Remaining limitations and deployment readiness

- Support is a **rule-based, database-grounded responder**, not an LLM-powered AI assistant. It reports recorded state/location and simple status-based delay reasons.
- ETA is a rough straight-line-distance estimate at a fixed assumed speed; it has no road routing or traffic input.
- The simulator’s Celery failure field is explicitly unavailable through the current public API. The outbox stores publish attempts/errors, but terminal task-failure metrics need live Celery/backend inspection.
- Rider `online` state is explicitly cleared by the scheduled `last_seen` sweep; there is no separate HTTP endpoint for manually marking a rider offline.
- Tracking uses per-client polling rather than Redis Pub/Sub, so stream read load increases with concurrent subscribers. Browser bearer-token clients need `fetch` streaming or another authenticated transport; native `EventSource` cannot set a custom Authorization header.
- Staff accounts need operational provisioning; self-registration creates customer accounts only.
- Later work verified Docker API/Celery health and PostgreSQL locking in an isolated test database. The isolated load run is recorded below; its low assignment success rate blocks a readiness claim.
- The original full-suite run emitted 36 deprecation warnings from `python-jose` UTC handling and Starlette/AnyIO. Priority 3 focused runs also emitted only those existing dependency warnings.

## Final assessment follow-up — 2026-12-27

### Priority 6 — isolated simulator

- Inspected and extended the existing `simulator/simulate.py`; no duplicate simulator was added. It now requires `--isolated`, rejects non-loopback URLs, performs and counts location heartbeats, moves rider coordinates, records accept outcomes, and verifies persisted assignments through authorized order reads.
- Ran the test using separate Compose project names, networks, and PostgreSQL volumes (`tomato-live-sim` and `tomato-live-sim-r2`). The existing `tomato-live` containers and `tomato-live_postgres_data` volume were left running and unchanged. Test containers were stopped without removing their volumes.
- The final isolated run created 100 rider actors and 200 orders. A read-only PostgreSQL check found all **200 orders READY**, **2 assigned**, and **198 unassigned**. Thus overall assignment success was **1%**.
- The simulator observed **800 successful heartbeat requests** in the API log. It recorded **2 successful acceptances**, **148 failed attempts** (147 “Offer is no longer active”, 1 “Offer expired”), and no transport/location operation failures.
- Mean latency for the two successful assignments was **64.053 s** (median 64.053 s, max 64.071 s). This is only the latency of successful deliveries in this run, not a percentile over all 200 orders.
- Read-only DB checks found **0 duplicate active offers**, **0 rider-capacity violations**, and **198 dispatch-outbox entries** with “No eligible rider is currently available”. The DB contained 1,456 expired offers at inspection time. These results show that the full dispatch workload did **not** pass; offers expired and most orders remained unassigned.
- The simulator's first run and the beginning of the second exposed that order preparation can continue beyond its polling timeout. The simulator was updated afterward to count completed preparations, report heartbeat totals, and include failed response details. The final database totals above are the authoritative results for that run; the post-run reporting correction was syntax/test checked, not followed by another 200-order execution.
- Celery worker `inspect ping` returned one online worker; Beat was running. The simulator cannot query terminal Celery task failures from a public API, so this is not a full failed-task count.

### Priority 7 — deployment readiness

| Check | Evidence/result |
|---|---|
| Docker Compose | YAML/config validation passed. Six services are defined: migration, API, worker, Beat, PostgreSQL, Redis. |
| Environment variables | `.env.example` documents the variables; `.env` and `.env.simulator` are excluded from Git/Docker build contexts. The actual GitHub commit history could not be checked because this workspace has no `.git` directory or remote. |
| PostgreSQL | PostgreSQL 16, internal-only service, persistent named volume, healthy `pg_isready`; Compose still hard-codes password `postgres`, so not production-safe. |
| Redis | Redis 7, internal-only service, health check passed; no authentication/TLS configured, so not production-safe. |
| Celery worker and Beat | Both were running in the existing and isolated stacks; worker `inspect ping` responded. |
| API / Swagger | Existing local API and isolated API returned 200 from `/health`; `/docs` and `/openapi.json` returned 200. |
| Public API without laptop | **Not satisfied / not demonstrated.** The workspace has only local Docker port bindings; no public host, HTTPS ingress, or deployed service URL was found. |
| Deployment documentation | README now describes local setup and explicitly documents that Compose is not production-ready. No production deployment target/configuration exists. |
| README setup/testing | README includes Compose start, Python test-environment setup, test command, API docs, and isolated simulator instructions. |
| Secrets in GitHub | **Unverified.** This is not a Git repository, so tracked files, branches, remote history, and GitHub secret scanning could not be inspected. Known hard-coded/sample values above must be replaced before deployment. |

### Assessment checklist

The exact M1–M7 and G1–G2 rubric text was not present in the workspace; this checklist maps only to evidence available in the code and QA report.

| Item | Status |
|---|---|
| M1–M5 | **Previously reported implemented** in the existing QA report. Regression suite excluding one suite-order failure: 33 passed, 8 PostgreSQL tests skipped. Exact rubric-to-feature mapping was not available for independent certification. |
| M6 — simulator | **Executed, but load result fails readiness:** 200 READY orders, 2 assignments, 198 unassigned, 1% overall success. No duplicate active offers or capacity violations observed. |
| M7 — AI support and tool calling | **Implemented and locally exercised:** Qwen 2.5 1.5B selects an allowlisted status, tracking, or delay tool; the backend executes it only after order authorization and builds factual output from database/tracking state. Deterministic fallback remains. Exact rubric wording was unavailable, so rubric-level certification remains pending. |
| G1–G2 | **Not verifiable:** names/requirements were not found in the repository or provided materials. |

### M7 implementation follow-up — 2026-12-27

- Added Ollama settings for URL, model, and timeout; Compose directs only the API container to `host.docker.internal:11434`, and `.env.example` names `qwen2.5:1.5b`. No model was downloaded or installed.
- The running Ollama endpoint reported the requested Qwen model available. Docker-to-host access returned HTTP 200. A real Qwen request selected `get_fresh_rider_tracking:location_and_eta`; the backend executed a test callback and returned its mock, non-customer data. The separate MiniGPT app was not touched.
- Support authorization occurs before the Ollama request and tool execution. Tool selection is constrained to an enumerated JSON schema; tools receive no model-provided order ID. The backend does not use model prose for facts; returned status, GPS, ETA, and delay values come from the already-authorized order, PostgreSQL history, and existing fresh-tracking service.
- Ollama connection errors, timeouts, or invalid tool selections use the existing deterministic responder.
- Rebuilt only the existing API container with `--no-deps`; `/health`, `/docs`, and `/openapi.json` returned **200**. The rebuilt container reported `OLLAMA_URL=http://host.docker.internal:11434`, invoked `qwen2.5:1.5b`, selected the tracking tool, and executed its test callback. PostgreSQL, Redis, worker, Beat, and the existing PostgreSQL volume were not recreated or reset.
- Focused support tests: **9 passed**, including unauthorized no-invocation, grounded status/location/delay tool execution, and unavailable-Ollama fallback. Full post-change suite: **38 passed, 1 failed, 8 skipped**. The failing stale-rider test passed when run alone; the eight PostgreSQL concurrency tests skipped because `POSTGRES_TEST_URL` was not set.

### Remaining blockers

- Dispatch under the measured 100-rider/200-order load had only 1% success and generated repeated expired offers; investigate worker/dispatch throughput and offer freshness before claiming load readiness.
- Production-grade secret handling, Redis access controls/TLS, PostgreSQL password configuration, HTTPS ingress, and an externally hosted deployment remain absent.
- GitHub history/secret status and exact assessment checklist wording remain unverified.
- The post-change full local test run reported 38 passed, 1 failed, 8 skipped. The failure was `test_stale_riders_are_marked_offline_and_can_recover` expecting 2 while receiving 3; it passed alone in an earlier run, so the suite-order/state-contamination cause is suspected but not proven. PostgreSQL tests skip without `POSTGRES_TEST_URL`.

## Final regression and assessment audit — 2026-12-27

This audit supersedes the earlier stale-rider and dispatch-load results above. Earlier figures remain as historical records of the pre-fix behavior.

- Complete test suite: **48 passed**, including all PostgreSQL concurrency tests against a separate database named `tomato_test`; zero skipped. The run emitted 80 dependency deprecation warnings.
- The stale-rider test failure was caused by its exact `== 2` assertion counting only its own fixture riders even though the shared in-memory SQLite database retains stale riders from earlier tests. The test now requires at least the two seeded stale riders and verifies their individual states. This changes no rider-worker behavior.
- A webhook test hard-coded the default development secret despite the isolated test environment injecting another secret. It now signs with the configured `settings.webhook_secret`.
- Dispatch load: **200/200** READY orders assigned with 100 riders and capacity two in an isolated Compose project; 61.7 seconds elapsed, zero offer expirations, zero no-eligible-rider outbox errors, zero duplicate assignments, and zero capacity violations. Assignment latency was 15.6 seconds mean, 15.7 median, 21.5 p95, and 23.3 maximum. The separate test volume was retained; the existing `tomato-live` stack and volume were not reset.
- Payment webhook tests cover raw-body HMAC-SHA256, malformed/forged/stale signatures, event replay idempotency, amount mismatch, missing orders, and payment-required order transitions. This verifies application behavior with tests, not a real payment provider or production signing credentials.
- Dispatch and acceptance coverage includes rider freshness/online checks, active offer capacity reservations, expiry, and PostgreSQL concurrent acceptance/dispatch locking. It does not prove every possible production race or workload.
- SSE/tracking tests cover authorization, event framing, status, disconnect, fresh/missing locations, and ETA calculation. Verification used TestClient and a Redis test double; no browser, proxy, or externally deployed SSE client was tested.
- M7 code and tests constrain Ollama to enumerated tool selections and bind backend callbacks to an order only after role/ownership authorization. A live local request using a generic prompt selected `get_fresh_rider_tracking:location_and_eta`; its callback returned mock data. No customer data was sent in that check.
- README dispatch guidance now documents retrying previously offered riders after their earlier offers are inactive. Architecture notes describe the same selection behavior.
- No Git repository metadata is present in this workspace, so Git status, tracked-file history, and remote secret scanning cannot be verified. `.gitignore` and `.dockerignore` exclude `.env` and `.env.simulator`; `.env.example` contains development placeholders, and Compose still has a local default PostgreSQL password. A targeted scan found no AWS key, GitHub token, private-key, or OpenAI-style key pattern in the selected project files; this is not a full credential audit.
- The original M1–M7/G1–G2 assessment rubric was not supplied or found in the workspace. Feature evidence can be mapped to implementation and tests, but exact rubric compliance cannot be certified. Public deployment, public ingress, and production readiness were not tested or demonstrated.
