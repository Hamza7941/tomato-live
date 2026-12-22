# Tomato Live - Architecture

Order dispatch and live tracking backend. One FastAPI service backed by Postgres (source of truth) and Redis (fast geo lookups, queueing, locking and pub/sub).

Live deployment: https://tomato-live-api-p2ed.onrender.com (Swagger at `/docs`)

## Overview

```
customer  -- POST /orders ------------>+
restaurant-- POST status ------------->+      +--SQL----------> Postgres
rider     -- POST location ----------->+ API  |                 (orders, offers, events, payments)
payment   -- mock webhook ------------>+FastAPI|
customer  <-- SSE /track --------------+      +--------------->  Redis
                                       |                         (GEO + last-seen, Lua guards,
                                       +--- embedded worker       stream queue, delayed ZSET,
                                            (dispatch loop)       pub/sub)
```

## Components

| Component | Responsibility |
|---|---|
| FastAPI app (`app/main.py`) | HTTP API, JWT auth with roles (customer, restaurant, rider, admin), rate limiting, error handling |
| Routers (`app/routers`) | `auth`, `orders`, `tracking`, `riders`, `payments`, `support`, `ops`, `eval` (test hooks) |
| Services (`app/services`) | Order state transitions, webhook signature verification, rate limiter |
| Dispatch worker (`app/worker.py`) | Consumes the dispatch queue and sends offers to riders. Runs embedded in the API process (`run_worker`) so one deployable is enough |
| Postgres | Durable data: users, orders, order events, offers, payment events |
| Redis | Rider positions (GEO) and last-seen, atomic guards (Lua), stream-based queue, delayed retries (ZSET), pub/sub for live tracking |

## Order lifecycle

1. **Place order** - `POST /api/orders` with an `Idempotency-Key` header. Replaying the same key returns the original order instead of creating a duplicate.
2. **Pay** - the payment provider calls `POST /api/payments/webhook`. On the first valid `payment.succeeded` event the order moves from `PLACED` / payment `PENDING` to `ACCEPTED` / `PAID`. An order cannot be accepted before payment succeeds (`409 payment_required`).
3. **Dispatch** - after acceptance the worker finds nearby riders using Redis GEO and sends time-limited offers.
4. **Accept / decline** - the rider accepts within 30 s via `POST /api/riders/{id}/offers/{offer_id}/accept`. A decline or an expired offer moves the order to the next rider.
5. **Track** - the customer follows the order through `GET /api/orders/{id}/track` (Server-Sent Events) and `GET /api/orders/{id}` (details with rider position and ETA).

## Rider availability

- Riders send `POST /api/riders/{id}/location` about every 5 s.
- Position goes into a Redis GEO set and a last-seen timestamp is stored.
- A rider silent for 60 s is treated as offline and gets no new offers.
- Rider capacity (max concurrent orders) is respected when offers are made.

## Payment webhook: correctness and safety

- **Signature** - header `X-Signature: t=<unix time>,v1=<hex>` where `v1 = HMAC-SHA256(secret, "<t>." + raw_body)`. The signature is computed over the exact raw bytes, never over re-serialised JSON.
- **Replay protection** - timestamps outside the tolerance window are rejected, and constant-time comparison is used.
- **Idempotency** - the event id is stored with a unique constraint. A repeated event returns `duplicate` and changes nothing.
- **Single transition** - a compare-and-set `UPDATE ... WHERE payment_status = 'PENDING' AND status = 'PLACED'` makes the payment-to-accepted transition happen exactly once, even if two different event ids arrive.
- **Amount check** - a paid amount that differs from the order total is rejected (`422 amount_mismatch`).

## Data stores

**Postgres** holds the durable record: orders and their items, order events (audit trail of each state change), offers, and processed payment events.

**Redis** holds fast, rebuildable state: rider GEO index and last-seen, Lua scripts for atomic checks, the dispatch queue (stream), delayed work (sorted set) and pub/sub channels that feed the SSE tracking stream.

## Cross-cutting concerns

- **Auth** - JWT bearer tokens, role checks per endpoint.
- **Rate limiting** - applied globally as an app dependency.
- **Errors** - one error shape: `{"error": {"code": "...", "message": "..."}}`.
- **Health** - `GET /health` checks Redis and Postgres; `GET /` returns a small status document.
- **Test hooks** - `POST /api/eval/actors` creates riders, restaurants and customers with JWTs. It only works when `ENABLE_EVAL=1`.

## Configuration

Set through environment variables: `DATABASE_URL`, `REDIS_URL`, `JWT_SECRET`, `WEBHOOK_SECRET`, `ENABLE_EVAL`, `ADMIN_EMAIL`, `ADMIN_PASSWORD`.

## Deployment

Docker image deployed as a Render web service, with Render Postgres and Render Key Value (Redis). The free tier spins down after inactivity, so the first request after idle can take about 50 s.

## Testing

- Unit and integration tests under the test suite.
- `scripts/simulate.py` simulates riders, restaurants and customers placing and delivering orders against any base URL (`--base`).
